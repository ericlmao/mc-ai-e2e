"""The camera: one real Minecraft client for the whole host, leased to one run at a time.

`mc-ai-e2e _camera` is the main process of the systemd user unit mc-ai-e2e-camera, which no run owns: a
run going down never stops it. It holds Xvfb, the client (Fabric + DebugBridge, started at the
title screen under one offline name) and its persistent MCP bridge (mcp-bridge.mjs), restarts the
client when it dies, parks it (frozen cgroup, memory pushed into zswap) after
camera.park_after_seconds without a lease and exits after camera.stop_after_seconds.

The lease is a host-wide flock (<runtime>/camera.lease.lock) held by the run supervisor of the
run that has the camera; its content names the run, player and server port. Because the run's
own process holds it, a run that stops or is killed frees it with it. The camera only joins the
port of the run that holds the lease: the bridge reads the allowed port from allow.json, which the
camera writes on `prepare` for the holder and removes when the lease ends.

Control socket (<cache>/camera/camera.sock, newline JSON like the run's control.sock):
  {"op": "status"}
  {"op": "prepare", "run", "player", "port", "name"}  thaw or start the client, switch its name
  {"op": "release", "run"}                             disconnect, forget the run, start the timers
  {"op": "stop"}
"""
import errno
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from . import common, slots, uds

UNIT = 'mc-ai-e2e-camera'
RECLAIM_PAUSE = 0.1


# ---- paths -----------------------------------------------------------------------------------
# The unit and the lease are host-wide, but the camera's files live under the cache home of the
# process that started it. The running camera names that directory in <runtime>/camera.json, and
# every caller (a run, the CLI) uses it, whatever its own MC_AI_E2E_HOME.
def own_home():
    return common.cache_home() / 'camera'


def pointer_path():
    return common.runtime_dir() / 'camera.json'


def is_camera_pid(pid):
    try:
        return b'_camera' in Path(f'/proc/{int(pid)}/cmdline').read_bytes().split(b'\0')
    except (OSError, ValueError, TypeError):
        return False


def running_home():
    """The directory of the camera running on this host, or None when none runs."""
    info = common.read_json(pointer_path()) or {}
    if info.get('home') and is_camera_pid(info.get('pid')) and Path(info['home']).is_dir():
        return Path(info['home'])
    return None


def publish(path):
    common.write_json(pointer_path(), {'home': str(Path(path).resolve()), 'pid': os.getpid()})


def unpublish():
    """Remove the pointer if this process wrote it (a newer camera may have replaced it)."""
    if (common.read_json(pointer_path()) or {}).get('pid') == os.getpid():
        pointer_path().unlink(missing_ok=True)


def home():
    path = running_home() or own_home()
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_path():
    return home() / 'state.json'


def control_path():
    return home() / 'camera.sock'


def bridge_path():
    return home() / 'bridge.sock'


def allow_path():
    return home() / 'allow.json'


def lease_lock_path():
    return common.runtime_dir() / 'camera.lease.lock'


def waiters_dir():
    path = common.runtime_dir() / 'camera-waiters'
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_state():
    return common.read_json(state_path()) or {}


# ---- the lease -------------------------------------------------------------------------------
def try_lease(info):
    """Take the host-wide lease when it is free: the open fd (keep it open to hold the lease), or
    None. info ({run, label, player, port, hold}) is written into the lock file for the others."""
    fd = slots.try_lock(lease_lock_path())
    if fd is None:
        return None
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps({**info, 'since': time.time(), 'pid': os.getpid()}).encode(), 0)
    return fd


def update_lease(fd, **changes):
    """Rewrite the holder's record (e.g. the player) while holding the lease."""
    try:
        info = json.loads(os.pread(fd, 4096, 0).decode() or '{}')
    except (OSError, ValueError):
        info = {}
    info.update(changes)
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(info).encode(), 0)


def lease_holder():
    """The holder's record, or None when the lease is free."""
    path = lease_lock_path()
    fd = slots.try_lock(path)
    if fd is not None:
        os.close(fd)
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {'run': '?', 'player': '?', 'since': time.time()}  # being written right now


def holds(run_id):
    h = lease_holder()
    return bool(h) and h.get('run') == run_id


def describe_holder(h, now=None):
    """'run 1123-101010-ab12/cam-a (player e2e_tester) for 42 s'."""
    if not h:
        return 'free'
    now = time.time() if now is None else now
    label = f'/{h["label"]}' if h.get('label') else ''
    hold = ', for the whole run (up --client)' if h.get('hold') else ''
    return f'run {h.get("run")}{label} (player {h.get("player")}{hold}) for {max(0, now - h.get("since", now)):.0f} s'


def register_waiter(run_id, label, player):
    return slots.queue_join(waiters_dir().name, run_id, label=label, player=player)


def waiters():
    """Live waiters for the lease, in arrival order (the order they are served in)."""
    return slots.queue_live(waiters_dir().name)


def lease_idle_expired(last_used, now, idle_seconds, hold=False):
    """True when the holder has not used the camera for idle_seconds (0 disables expiry; a lease
    held for the whole run never expires)."""
    return not hold and bool(idle_seconds) and now - last_used >= idle_seconds


class LeaseState:
    """Run-side lease state machine: free -> waiting -> joining -> held -> returning -> free.
    A failed join returns the player (joining -> returning); a run that stops while waiting or
    holding drops straight to free (nothing to hand back once the run's processes are gone)."""
    TRANSITIONS = {'free': {'waiting'}, 'waiting': {'joining', 'free'},
                   'joining': {'held', 'returning', 'free'}, 'held': {'returning', 'free'},
                   'returning': {'free'}}

    def __init__(self):
        self.state = 'free'

    def to(self, new):
        if new not in self.TRANSITIONS[self.state]:
            raise ValueError(f'camera lease: {self.state} -> {new} is not allowed')
        self.state = new
        return self


def timer_action(state, idle_since, now, park_after, stop_after):
    """What an unleased camera does next: 'stop' after stop_after seconds without a lease,
    'park' (an idle one) after park_after; None otherwise. 0 disables a timer."""
    if state not in ('idle', 'parked') or idle_since is None:
        return None
    idle = now - idle_since
    if stop_after and idle >= stop_after:
        return 'stop'
    if state == 'idle' and park_after and idle >= park_after:
        return 'park'
    return None


# `shot --do` steps: player subcommands that are passed through the client driver as typed.
DO_COMMANDS = ('cmd', 'say', 'chat', 'screen', 'click', 'drag', 'close', 'inv', 'item', 'hud', 'hotbar',
               'expect', 'run', 'hover', 'mc')


def parse_do(step, run, player, allowed=DO_COMMANDS, label='--do'):
    """'cmd sv --wait-screen 6' -> ['cmd', run, '--as', player, 'sv', '--wait-screen', '6']."""
    try:
        words = shlex.split(step)
    except ValueError as e:
        raise ValueError(f'{label} {step!r}: {e}')
    if not words:
        raise ValueError(f'{label} needs a player subcommand, e.g. {label} "cmd sv --wait-screen"')
    if words[0] not in allowed:
        raise ValueError(f'{label} {words[0]!r}: not a player subcommand (one of {", ".join(allowed)})')
    if '--as' in words:
        raise ValueError(f'{label} {step!r}: the steps act as one player; give --as before the steps')
    return [words[0], run, '--as', player, *words[1:]]


def park_target(current, target, step):
    """Bytes for the next memory.reclaim write while parking (as memcap.next_reclaim)."""
    return max(0, min(step, current - target))


# ---- the unit, seen from a run or the CLI ----------------------------------------------------
def unit_active():
    out = subprocess.run(['systemctl', '--user', 'is-active', UNIT], capture_output=True, text=True)
    return out.stdout.strip() in ('active', 'activating', 'reloading')


def launch_unit(config, name):
    """Start the camera unit (the caller waits for it to become idle)."""
    conf, limits = config['camera'], config['limits']
    d = own_home()  # the camera it starts publishes this directory, never another camera's
    d.mkdir(parents=True, exist_ok=True)
    common.write_json(d / 'config.json', config)
    common.write_json(d / 'request.json', {'name': name})
    for stale in ('state.json', 'allow.json'):
        (d / stale).unlink(missing_ok=True)
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'XDG_RUNTIME_DIR', 'MC_AI_E2E_HOME', 'LANG')
           if k in os.environ}
    log = d / 'camera.log'
    subprocess.run(['systemctl', '--user', 'reset-failed', UNIT], capture_output=True)
    cmd = ['systemd-run', '--user', '--collect', '--quiet', f'--unit={UNIT}', f'--slice={limits["slice"]}',
           f'--working-directory={d}', '-p', f'MemoryMax={conf["memory_max"]}',
           '-p', f'MemoryHigh={conf["memory_high"]}', '-p', f'CPUWeight={limits["cpu_weight"]}',
           '-p', 'KillMode=mixed', '-p', 'TimeoutStopSec=30', '-p', 'Delegate=yes',
           '-p', f'StandardOutput=append:{log}', '-p', f'StandardError=append:{log}',
           *[f'--setenv={k}={v}' for k, v in env.items()], '--',
           sys.executable, str(common.SCRIPT), '_camera']
    subprocess.run(cmd, check=True, capture_output=True)


def control(message, timeout=600, on_progress=None):
    """One request to the camera's control socket; the final result (ok False on failure)."""
    result = None
    try:
        for m in uds.exchange(control_path(), message, timeout):
            if m.get('event') == 'progress':
                if on_progress:
                    on_progress(m['message'])
            else:
                result = m
    except (uds.ChannelError, ValueError) as e:
        return {'ok': False, 'error': f'camera control: {e}'}
    return result or {'ok': False, 'error': 'camera control: no result'}


def wait_running(timeout, alive=lambda: True):
    """Wait until the camera answers status in a usable state; return its status, or None."""
    deadline = time.time() + timeout
    while time.time() < deadline and alive():
        if control_path().exists():
            r = control({'op': 'status'}, timeout=10)
            if r.get('ok') and r['state'] in ('idle', 'parked', 'leased'):
                return r
            if r.get('ok') and r['state'] == 'failed':
                return r
        if not unit_active() and time.time() > deadline - timeout + 5:
            return None
        time.sleep(0.5)
    return None


def memory(state=None):
    """The camera's memory in MiB: unit total, client leaf (current, zswap compressed and what
    it holds raw), and the client JVM's resident set."""
    from . import memcap
    state = state or read_state()
    out = {}
    for key, path in (('unit', state.get('cgroup')), ('client', state.get('client_cgroup'))):
        s = memcap.stats(path)
        if s:
            out[f'{key}_mb'] = s.get('current_mb')
            if key == 'client':
                out['zswap_mb'], out['zswapped_mb'] = s.get('zswap_mb'), s.get('zswapped_mb')
            else:
                out['unit_zswap_mb'], out['unit_zswapped_mb'] = s.get('zswap_mb') or 0, s.get('zswapped_mb') or 0
    resident = memcap.cgroup_rss_mb(state.get('cgroup'))
    if resident is not None:
        out['resident_mb'] = resident
        out['footprint_mb'] = resident + out.get('unit_zswap_mb', 0)
    pid = (state.get('pids') or {}).get('java')
    if pid and common.pid_alive(pid):
        out['client_rss_mb'] = memcap.proc_rss_mb(pid)
    return out


def format_memory(m):
    """The camera unit's real footprint: what its processes hold resident plus what zswap holds
    compressed for it (a parked client is mostly the latter), the same in every state."""
    if m.get('footprint_mb') is None:
        return f' unit={m.get("unit_mb")}MB' if m.get('unit_mb') is not None else ''
    text = f' mem={m["footprint_mb"]}MB(resident {m["resident_mb"]}MB'
    if m.get('unit_zswap_mb'):
        text += f' + compressed {m["unit_zswap_mb"]}MB holding {m.get("unit_zswapped_mb")}MB'
    return text + ')'


def describe(state=None):
    """One status line for `mc-ai-e2e status` and `camera status`."""
    state = state if state is not None else read_state()
    if not unit_active():
        return 'camera: stopped'
    m = memory(state)
    mem = format_memory(m)
    st = state.get('state', 'starting')
    h = lease_holder()
    line = f'camera: {st} as {state.get("name")}{mem}'
    if h:
        line += f'; leased to {describe_holder(h)}'
    w = waiters()
    if w:
        line += '; waiting: ' + ', '.join(f'{x["run"]}{"/" + x["label"] if x.get("label") else ""} '
                                          f'({x["player"]}, {time.time() - x["since"]:.0f} s)' for x in w)
    return line


# ---- the camera unit's own process -----------------------------------------------------------
def own_cgroup():
    try:
        rel = Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1]
    except (OSError, IndexError):
        return None
    path = Path('/sys/fs/cgroup' + rel)
    return path if rel.endswith('.service') and path.is_dir() else None


def stop_process(proc, grace):
    if proc is None or proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def tail(path, n=12):
    try:
        return Path(path).read_text(errors='replace').splitlines()[-n:]
    except OSError:
        return []


# Close any screen first: a menu left open when the connection drops stays on screen in the next
# world the client joins.
DROP = ("def C = java.type('net.minecraft.network.chat.Component')\n"
        "return sync { if (player == null) { mc.setScreen(null); return false }; player.closeContainer(); "
        "mc.setScreen(null); player.connection.getConnection().disconnect(C.literal('mc-ai-e2e camera')); true }")

# Replace the client's User (its offline name and UUID) in place; the next join logs in under it.
# DebugBridge hands scripts wrapped objects (GroovyJavaObject); getTarget() is the real one, whose
# classes carry intermediary names, so the User field and constructor are found by type.
RENAME = """def unwrap = { o -> o.getClass().getMethod('getTarget').invoke(o) }
def name = NAME
def uuid = UUID.nameUUIDFromBytes(('OfflinePlayer:' + name).getBytes('UTF-8'))  // UUIDUtil's offline UUID
return sync {
  if (player != null) return 'connected'
  def m = unwrap(mc), old = unwrap(mc.getUser())
  def f = m.getClass().getDeclaredFields().find { it.getType() == old.getClass() }
  if (f == null) return 'no User field'
  def c = old.getClass().getConstructors().find { it.getParameterTypes().toList() ==
    [String, UUID, String, Optional, Optional] }
  if (c == null) return 'no User(String, UUID, String, Optional, Optional) constructor'
  f.setAccessible(true)
  f.set(m, c.newInstance(name, uuid, '0', Optional.empty(), Optional.empty()))
  def now = mc.getUser()
  now.getName() == name && now.getProfileId().toString() == uuid.toString() ? 'ok'
    : ('mismatch ' + now.getName() + ' ' + now.getProfileId())
}"""


# What one lease may leave in the client, undone before the next: packet logging (`packets`) and
# the run's own resource pack (`reload --pack`, ids file/mc-ai-e2e-*). The Packet Logger's classes
# are not remapped, so they are reached by reflection through the game's class loader.
RESET = """def real = { o -> try { o.getClass().getMethod('getTarget').invoke(o) } catch (NoSuchMethodException e) { o } }
try {
  def Cfg = Class.forName('dev.redstone.packetlogger.config.ModConfig', true, real(mc).getClass().getClassLoader())
  Cfg.getField('logPackets').setBoolean(Cfg.getMethod('getInstance').invoke(null), false)
} catch (ClassNotFoundException e) { }
def reloaded = sync {
  def repo = mc.getResourcePackRepository()
  def ids = new ArrayList(java.list(repo.getSelectedIds()))
  def keep = ids.findAll { !it.startsWith('file/PREFIX') }
  if (keep.size() == ids.size()) return false
  repo.setSelected(keep)
  mc.reloadResourcePacks()
  true
}
def deadline = System.currentTimeMillis() + 60000
while (reloaded && System.currentTimeMillis() < deadline && sync { mc.getOverlay() != null }) Thread.sleep(100)
return reloaded ? 'reloaded' : 'clean'"""
PACK_PREFIX = 'mc-ai-e2e-'


def client_dir():
    return home() / 'client'


def packet_log_dir():
    """Where the Packet Logger writes, one packets_<time>_<world>.log per join."""
    return client_dir() / 'packet-logger'


def packs_dir():
    return client_dir() / 'resourcepacks'


def clear_packet_logs():
    for f in packet_log_dir().glob('packets_*.log'):
        f.unlink(missing_ok=True)


def clear_extras():
    """Delete packet logs and run packs a lease left behind (the client no longer uses them)."""
    clear_packet_logs()
    for f in packs_dir().glob(PACK_PREFIX + '*'):
        shutil.rmtree(f) if f.is_dir() and not f.is_symlink() else f.unlink(missing_ok=True)


class Camera:
    def __init__(self):
        self.dir = own_home()
        self.dir.mkdir(parents=True, exist_ok=True)
        publish(self.dir)
        self.config = common.read_json(self.dir / 'config.json')
        self.conf, self.client_conf = self.config['camera'], self.config['client']
        self.procs = {}
        self.lock = threading.RLock()
        self.wanted = threading.Event()  # a lease waits for the lock: a running park gives up
        self.stop_reason = None
        self.lease = None   # {run, player, port} of the run the camera serves
        self.cg = None      # the client leaf (Xvfb, the client JVM, the bridge)
        self.unit_cg = own_cgroup()
        name = (common.read_json(self.dir / 'request.json') or {}).get('name') or self.config['players']['default']
        self.state = {'state': 'starting', 'name': name, 'generation': 0, 'pid': os.getpid(),
                      'started': common.now(), 'idle_since': time.time(), 'client_restarts': 0,
                      'timings': {}, 'pids': {}, 'cgroup': str(self.unit_cg) if self.unit_cg else None,
                      'bridge_port': int(self.conf['bridge_port'])}

    # ---- bookkeeping -------------------------------------------------------------------------
    def log(self, message):
        print(f'{time.strftime("%H:%M:%S")} {message}', flush=True)

    def save(self, **updates):
        self.state.update(updates)
        self.state['updated'] = common.now()
        common.write_json(state_path(), self.state)

    def on_signal(self, signum, _frame):
        self.stop_reason = self.stop_reason or f'signal {signal.Signals(signum).name}'

    # ---- cgroups -----------------------------------------------------------------------------
    def setup_cgroup(self):
        """Split the delegated unit: this process in `supervisor`, everything it starts in
        `client` (frozen and squeezed into zswap when parked, writeback to disk off)."""
        unit = self.unit_cg
        if unit is None:
            self.log('not in a systemd unit of its own: parking only stops the frame rate')
            return
        try:
            for leaf in ('supervisor', 'client'):
                (unit / leaf).mkdir(exist_ok=True)
            for pid in (unit / 'cgroup.procs').read_text().split():
                try:
                    (unit / 'supervisor' / 'cgroup.procs').write_text(pid)
                except ProcessLookupError:
                    pass
            (unit / 'cgroup.subtree_control').write_text('+memory')
            wb = unit / 'client' / 'memory.zswap.writeback'
            if wb.exists():
                wb.write_text('0')
            self.cg = unit / 'client'
            self.save(client_cgroup=str(self.cg))
        except OSError as e:
            self.log(f'cannot split {unit} ({e}); parking only stops the frame rate')

    def launcher(self):
        return ['/bin/sh', '-c', 'echo $$ > "$0" && exec "$@"', str(self.cg / 'cgroup.procs')] if self.cg else []

    def cg_write(self, name, value):
        (self.cg / name).write_text(str(value))

    def cg_int(self, name):
        try:
            return int((self.cg / name).read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    # ---- processes ---------------------------------------------------------------------------
    def start_xvfb(self):
        read_fd, write_fd = os.pipe()
        width, height = self.client_conf['resolution'].split('x')
        with open(self.dir / 'xvfb.log', 'ab') as out:
            self.procs['xvfb'] = subprocess.Popen(
                # -noreset: a client that exits must not reset the server (a reset writes the display
                # number to the closed -displayfd pipe again, and Xvfb dies of it).
                self.launcher() + ['Xvfb', '-displayfd', str(write_fd), '-screen', '0', f'{width}x{height}x24',
                                   '-nolisten', 'tcp', '-noreset'], pass_fds=(write_fd,), stdout=out, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
        os.close(write_fd)
        ready, _, _ = select.select([read_fd], [], [], 30)
        text = os.read(read_fd, 64).decode().strip() if ready else ''
        os.close(read_fd)
        if not text.isdigit():
            raise RuntimeError(f'Xvfb did not report a display: {tail(self.dir / "xvfb.log", 3)}')
        self.save(display=f':{text}', pids={**self.state['pids'], 'xvfb': self.procs['xvfb'].pid})

    def assemble_client(self):
        from . import render, setup
        client = self.dir / 'client'
        for sub in ('mods', 'config'):
            (client / sub).mkdir(parents=True, exist_ok=True)
        jars = setup.camera_mod_jars(self.config)
        names = {jar.name for jar in jars}
        for old in (client / 'mods').glob('*.jar'):
            if old.name not in names:
                old.unlink()
        for jar in jars:
            if not (client / 'mods' / jar.name).exists():
                try:
                    os.link(jar, client / 'mods' / jar.name)
                except OSError:
                    shutil.copy2(jar, client / 'mods' / jar.name)
        (client / 'config' / 'debugbridge.json').write_text(render.render_debugbridge(self.state['bridge_port']))
        (client / 'config' / 'packet-logger-config.json').write_text(render.render_packet_logger())
        clear_extras()
        (client / 'options.txt').write_text(render.render_options(self.client_conf['options']))
        (self.dir / 'tmp').mkdir(exist_ok=True)
        return client

    def start_client(self, name):
        from . import setup, supervisor
        port = self.state['bridge_port']
        deadline = time.time() + 30  # a client that is still shutting down holds it a moment
        while not slots.port_free(port):
            if time.time() > deadline:
                raise RuntimeError(f'DebugBridge port {port} is in use (camera.bridge_port)')
            time.sleep(0.5)
        client, conf = self.assemble_client(), self.client_conf
        jvm = ','.join([*conf['jvm_args'], *supervisor.cds_args(conf, f'client-{self.config["minecraft"]["version"]}'),
                        f'-Xmx{conf["heap"]}', f'-Djava.io.tmpdir={self.dir / "tmp"}'])
        cmd = self.launcher() + [
            str(common.cache_home() / 'bin' / 'portablemc'), '--main-dir', str(setup.client_main()),
            'start', '--jvm', setup.java(), '--mc-dir', str(client), f'--jvm-arg={jvm}',
            '-u', name, '--resolution', conf['resolution'], setup.client_version(self.config)]
        env = dict(os.environ, DISPLAY=self.state['display'], LIBGL_ALWAYS_SOFTWARE='true',
                   GALLIUM_DRIVER='llvmpipe', LP_NUM_THREADS=str(conf['llvmpipe_threads']),
                   **supervisor.jvm_env(conf))
        started = time.time()
        with open(client / 'launch.log', 'wb') as out:
            self.procs['client'] = subprocess.Popen(cmd, cwd=client, env=env, stdout=out, stderr=subprocess.STDOUT,
                                                    stdin=subprocess.DEVNULL, start_new_session=True)
        self.save(name=name, pids={**self.state['pids'], 'client': self.procs['client'].pid})
        deadline = started + conf['join_timeout']
        while not slots.port_open(port):
            if self.procs['client'].poll() is not None:
                raise RuntimeError(f'client exited with code {self.procs["client"].returncode}: '
                                   f'{tail(client / "launch.log", 3)}')
            if time.time() > deadline or self.stop_reason:
                raise RuntimeError(f'no DebugBridge port {port} after {conf["join_timeout"]} s')
            time.sleep(0.5)
        self.start_bridge()
        java = self.java_pid()
        self.save(pids={**self.state['pids'], 'java': java})
        return time.time() - started

    def java_pid(self):
        proc = self.procs.get('client')
        try:  # portablemc runs java as a child
            kids = Path(f'/proc/{proc.pid}/task/{proc.pid}/children').read_text().split()
            return int(kids[0]) if kids else proc.pid
        except (OSError, ValueError, AttributeError):
            return proc.pid if proc else None

    def start_bridge(self):
        from . import setup, supervisor
        sock = bridge_path()
        sock.unlink(missing_ok=True)
        env = dict(os.environ, MCDEV_DIR=str(setup.mcdev_dir()), MCDEV_RUN_COMMAND='1',
                   DEBUGBRIDGE_PORT=str(self.state['bridge_port']), SERVER_PORT='lease',
                   ALLOW_FILE=str(allow_path()), BRIDGE_SOCKET=str(sock),
                   OUT_DIR=str(self.dir / 'tmp' / 'mcp-out'), **supervisor.bridge_fps_env(self.client_conf))
        with open(self.dir / 'bridge.log', 'ab') as out:
            self.procs['bridge'] = subprocess.Popen(
                self.launcher() + ['node', str(common.LIB_DIR / 'mcp-bridge.mjs')], env=env, stdout=out,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        self.save(pids={**self.state['pids'], 'bridge': self.procs['bridge'].pid})
        deadline = time.time() + 60
        while time.time() < deadline:
            if sock.exists():
                try:
                    if uds.request(sock, {'ping': True}, timeout=30).get('ok'):
                        return
                except (uds.ChannelError, ValueError):
                    pass
            if self.procs['bridge'].poll() is not None:
                break
            time.sleep(0.3)
        raise RuntimeError(f'the MCP bridge did not answer: {tail(self.dir / "bridge.log", 3)}')

    def stop_client(self):
        """Stop the bridge and the client, and wait for the client JVM (portablemc's child)."""
        java = self.state['pids'].get('java')
        stop_process(self.procs.get('bridge'), 3)
        stop_process(self.procs.get('client'), 10)
        deadline = time.time() + 15
        while java and common.pid_alive(java) and time.time() < deadline:
            time.sleep(0.2)
        if java and common.pid_alive(java):
            try:
                os.kill(java, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def boot(self, name, why):
        """(Re)start the client (and Xvfb when needed) under name; state idle afterwards. The
        generation changes first, so a run holding a lease hands its player back at once."""
        gen = self.state['generation'] + 1
        self.save(state='starting', message=why, generation=gen)
        self.stop_client()
        for attempt in (1, 2):  # a client can die at start-up (GLFW init) after its port opened
            if self.procs.get('xvfb') is None or self.procs['xvfb'].poll() is not None:
                self.start_xvfb()
            seconds = self.start_client(name)
            time.sleep(1)
            try:
                if self.procs['client'].poll() is None and self.groovy('return sync { mc.getWindow() != null }'):
                    break
            except (RuntimeError, uds.ChannelError, ValueError) as e:
                self.log(f'client start check: {e}')
            if attempt == 2:
                raise RuntimeError(f'the client died at start-up twice: {tail(self.dir / "client" / "launch.log", 3)}')
            self.log('the client died at start-up; starting it again')
            self.stop_client()
        self.log(f'client {gen} ready as {name} in {seconds:.1f} s ({why})')
        self.save(state='idle', message=None, idle_since=time.time(),
                  timings={**self.state['timings'], 'cold_start_s': round(seconds, 1)})
        return seconds

    def bridge_call(self, calls, timeout=60):
        r = uds.request(bridge_path(), {'calls': [{'name': n, 'arguments': a} for n, a in calls],
                                        'out_dir': str(self.dir / 'tmp' / 'mcp-out')}, timeout=timeout)
        texts = [c.get('text', '') for x in r.get('results', []) for c in x.get('content', []) if c.get('type') == 'text']
        if not r.get('ok'):
            raise RuntimeError(r.get('error') or ' '.join(texts)[:300] or 'bridge call failed')
        return texts

    def groovy(self, code, timeout=30):
        from . import client
        texts = self.bridge_call([('mc_execute', {'code': code})], timeout)
        return client.parse_execute_text(''.join(t + '\n' for t in texts))[1]

    def drop_connection(self):
        """Disconnect, then undo what the last lease left: packet logging and its resource pack."""
        try:
            return self.groovy(DROP)
        except (RuntimeError, uds.ChannelError, ValueError) as e:
            self.log(f'drop connection: {e}')
            return None
        finally:
            try:
                if self.groovy(RESET.replace('PREFIX', PACK_PREFIX), timeout=90) == 'reloaded':
                    self.log('removed a run resource pack and reloaded')
            except (RuntimeError, uds.ChannelError, ValueError) as e:
                self.log(f'reset: {e}')
            clear_extras()

    # ---- parking -----------------------------------------------------------------------------
    def park(self):
        """Freeze the client leaf and push its memory into zswap: stepwise memory.reclaim down to
        camera.park_memory_high, then memory.high there so it stays."""
        if self.cg is None:
            return
        started = time.time()
        before = self.cg_int('memory.current') or 0
        try:
            self.cg_write('cgroup.freeze', 1)
            deadline = time.time() + 10
            while not self.wanted.is_set() and 'frozen 1' not in (self.cg / 'cgroup.events').read_text() and time.time() < deadline:
                time.sleep(0.05)
            target = common.size_mb(self.conf['park_memory_high']) << 20
            step = int(self.conf.get('park_reclaim_step_mb', 64)) << 20
            for _ in range(400):
                if self.wanted.is_set():
                    self.log('park interrupted by a lease')
                    self.unpark()
                    return
                amount = park_target(self.cg_int('memory.current') or 0, target, step)
                if not amount:
                    break
                try:
                    self.cg_write('memory.reclaim', amount)
                except OSError as e:
                    if e.errno == errno.EAGAIN:
                        break
                    raise
                time.sleep(RECLAIM_PAUSE)
            self.cg_write('memory.high', max(target, self.cg_int('memory.current') or 0))
        except OSError as e:
            self.log(f'park: {e}; thawing')
            self.unpark()
            return
        after = memory(self.state)
        self.log(f'parked in {time.time() - started:.1f} s: client leaf {before >> 20} MB -> '
                 f'{after.get("client_mb")} MB (zswap {after.get("zswap_mb")} MB holding {after.get("zswapped_mb")} MB)')
        self.save(state='parked', parked_at=time.time(), parked_memory=after,
                  timings={**self.state['timings'], 'park_s': round(time.time() - started, 1)})

    def unpark(self):
        if self.cg is None:
            return 0
        started = time.time()
        try:
            self.cg_write('memory.high', 'max')
            self.cg_write('cgroup.freeze', 0)
        except OSError as e:
            self.log(f'unpark: {e}')
        try:
            uds.request(bridge_path(), {'ping': True}, timeout=60)
        except (uds.ChannelError, ValueError) as e:
            self.log(f'unpark: bridge ping {e}')
        seconds = time.time() - started
        self.save(state='idle', timings={**self.state['timings'], 'unpark_s': round(seconds, 2)})
        self.log(f'unparked in {seconds:.2f} s')
        return seconds

    # ---- control -----------------------------------------------------------------------------
    def open_control(self):
        path = control_path()
        path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(old)
        sock.listen(8)
        self.control_sock = sock
        threading.Thread(target=self.control_loop, daemon=True, name='control').start()

    def control_loop(self):
        while True:
            try:
                conn, _ = self.control_sock.accept()
            except OSError:
                return
            threading.Thread(target=self.control_conn, args=(conn,), daemon=True).start()

    def control_conn(self, conn):
        with conn:
            uds.serve_lines(conn, self.control_request)

    def control_request(self, req, send):
        op = req.get('op')
        if op == 'status':
            return send({'event': 'result', 'ok': True, **self.status()})
        if op == 'stop':
            self.stop_reason = 'camera stop'
            return send({'event': 'result', 'ok': True})
        handler = {'prepare': self.ctl_prepare, 'release': self.ctl_release}.get(op)
        if handler is None:
            return send({'event': 'result', 'ok': False, 'error': f'unknown op {op!r}'})
        if op == 'prepare':
            self.wanted.set()
        try:
            got = self.lock.acquire(timeout=300)
        finally:
            self.wanted.clear()
        if not got:
            return send({'event': 'result', 'ok': False, 'error': 'camera busy'})
        try:
            send({'event': 'result', 'ok': True, **handler(req, send)})
        except Exception as e:  # report to the run; the camera keeps going
            self.log(f'{op}: {e.__class__.__name__}: {e}')
            send({'event': 'result', 'ok': False, 'error': f'{e}'})
        finally:
            self.lock.release()

    def status(self):
        return {'state': self.state['state'], 'name': self.state['name'], 'generation': self.state['generation'],
                'display': self.state.get('display'), 'bridge_port': self.state['bridge_port'],
                'lease': self.lease, 'memory': memory(self.state), 'timings': self.state['timings'],
                'client_restarts': self.state['client_restarts']}

    def ctl_prepare(self, req, send):
        """Make the client usable for the lease holder's join under req['name']."""
        h = lease_holder()
        if not h or h.get('run') != req.get('run'):
            raise RuntimeError(f'run {req.get("run")} does not hold the camera lease ({describe_holder(h)})')
        out = {'cold_s': None, 'unpark_s': None, 'rename': None}
        if self.state['state'] == 'failed':  # (a start in progress holds the lock until it is done)
            out['cold_s'] = round(self.boot(req['name'], f'lease of {req["run"]}'), 1)
        if self.state['state'] == 'parked':
            out['unpark_s'] = round(self.unpark(), 2)
        self.drop_connection()
        try:  # the client's own idea of its name, not only ours
            self.state['name'] = self.groovy('return sync { mc.getUser().getName() }') or self.state['name']
        except (RuntimeError, uds.ChannelError, ValueError) as e:
            self.log(f'prepare: cannot read the client name: {e}')
        if req['name'] != self.state['name']:
            result = None
            if not req.get('relaunch'):
                try:
                    result = self.groovy(RENAME.replace('NAME', json.dumps(req['name'])))
                except (RuntimeError, uds.ChannelError, ValueError) as e:
                    result = str(e)
            if result == 'ok':
                self.log(f'renamed {self.state["name"]} -> {req["name"]} at runtime')
                out['rename'] = 'runtime'
                self.save(name=req['name'])
            else:
                if result:
                    self.log(f'runtime rename to {req["name"]} failed ({result}); relaunching')
                send({'event': 'progress', 'message': f'relaunching the client as {req["name"]} (a cold start)'})
                out['cold_s'] = round(self.boot(req['name'], f'name {req["name"]}'), 1)
                out['rename'] = 'relaunch'
        self.lease = {'run': req['run'], 'player': req['name'], 'port': int(req['port'])}
        common.write_json(allow_path(), {'run': req['run'], 'port': int(req['port'])})
        self.save(state='leased', lease=self.lease, leases=self.state.get('leases', 0) + 1)
        return {**out, **self.status()}

    def ctl_release(self, req, send):
        if self.lease and req.get('run') not in (None, self.lease['run']):
            raise RuntimeError(f'the camera serves run {self.lease["run"]}, not {req.get("run")}')
        self.end_lease('released')
        return self.status()

    def end_lease(self, why):
        if self.lease is None:
            return
        allow_path().unlink(missing_ok=True)
        self.drop_connection()
        self.log(f'lease of {self.lease["run"]} ended ({why})')
        self.lease = None
        self.save(state='idle', lease=None, idle_since=time.time())

    # ---- steady state ------------------------------------------------------------------------
    def watch(self):
        park_after, stop_after = int(self.conf['park_after_seconds']), int(self.conf['stop_after_seconds'])
        while not self.stop_reason:
            time.sleep(1)
            if not self.lock.acquire(blocking=False):
                continue
            try:
                self.check(park_after, stop_after)
            except Exception as e:  # keep the camera alive
                self.log(f'watch: {e.__class__.__name__}: {e}')
            finally:
                self.lock.release()

    def check(self, park_after, stop_after):
        st = self.state['state']
        if self.lease:  # the holder's run went away (stopped, killed, or released elsewhere)
            h = lease_holder()
            if not h or h.get('run') != self.lease['run']:
                self.end_lease('the holder no longer holds the lease')
                return
        if st == 'parked':
            pass
        elif st in ('idle', 'leased'):
            for name in ('xvfb', 'client', 'bridge'):
                proc = self.procs.get(name)
                if proc is not None and proc.poll() is not None:
                    self.log(f'{name} exited with code {proc.returncode}: {tail(self.dir / "client" / "launch.log", 3) if name == "client" else ""}')
                    if name == 'bridge':
                        self.start_bridge()
                        return
                    allow_path().unlink(missing_ok=True)
                    self.lease = None
                    self.save(lease=None, client_restarts=self.state['client_restarts'] + 1)
                    try:
                        self.boot(self.state['name'], f'{name} exited')
                    except RuntimeError as e:
                        self.log(f'restart failed: {e}')
                        self.save(state='failed', message=str(e))
                    return
        action = timer_action(st, self.state.get('idle_since'), time.time(), park_after, stop_after)
        if action == 'park':
            self.park()
        elif action == 'stop':
            self.stop_reason = f'no lease for {stop_after} s'

    def teardown(self):
        self.log(f'teardown: {self.stop_reason}')
        self.save(state='stopping')
        if getattr(self, 'control_sock', None) is not None:
            self.control_sock.close()
        if self.cg is not None:
            try:
                self.cg_write('memory.high', 'max')
                self.cg_write('cgroup.freeze', 0)
            except OSError:
                pass
        allow_path().unlink(missing_ok=True)
        self.stop_client()
        stop_process(self.procs.get('xvfb'), 3)
        for p in (control_path(), bridge_path()):
            p.unlink(missing_ok=True)
        self.save(state='stopped', stop_reason=self.stop_reason)
        unpublish()  # last: until here runs from other cache homes see 'stopping' and wait

    def run(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        self.save()
        self.setup_cgroup()
        self.open_control()
        try:
            try:
                with self.lock:  # a prepare waits for the cold start
                    self.boot(self.state['name'], 'cold start')
            except Exception as e:
                self.log(f'start failed: {e}')
                self.save(state='failed', message=str(e))
                self.stop_reason = self.stop_reason or f'start failed: {e}'
            self.watch()
        finally:
            self.teardown()
        return 0


def main():
    return Camera().run()
