"""The per-run supervisor (`mc-ai-e2e _supervise <run dir>`), normally the main process of the run's
transient systemd user service. It takes a slot, boots the server and the bot players, holds the
camera lease while a player is shown by the host's real client (lease.py, camera.py), watches
them, and tears everything down on SIGTERM, idle timeout or max lifetime."""
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from . import camera, capture, client, common, lease, memcap, players, rcon, render, setup, slots, uds

PLUGIN_ERROR = re.compile(r'Error occurred while enabling|Could not load|Failed to open plugin jar')
# WARN/ERROR lines a plugin logged under its own [Name] tag: findings, kept in plugin_log_issues.
PLUGIN_ISSUE = re.compile(r'^\[[\d:]+ (WARN|ERROR)\]: \[(?!(?:minecraft|Server|Spark|spark)\])[\w .-]+\]')


class RunFailed(Exception):
    def __init__(self, reason, lines=()):
        super().__init__(reason)
        self.reason, self.lines = reason, list(lines)


USABLE = ('ready', 'degraded')  # degraded: up, but a restart hit plugin enable errors
HOST_RESTART_PAUSE = 10  # seconds between restarts of a bot host that keeps dying
PROBE_INTERVAL = 30    # seconds between responsiveness probes of a capped server
PROBE_TIMEOUT = 10     # an RCON probe slower than this counts as a timeout
PROBE_FAILURES = 2     # consecutive timeouts that lift the cap


def joined_pattern(player):
    p = re.escape(player)
    return re.compile(rf'\b{p} joined the game|\b{p}\[/[^\]]+\] logged in with entity id')


def cds_args(section, name):
    """Class Data Sharing with a dynamic archive per Paper build / client version, kept in the
    cache: the first JVM writes it on exit, later ones map it (a stale one is rebuilt)."""
    if not section.get('cds'):
        return []
    directory = common.cache_home() / 'cds'
    directory.mkdir(parents=True, exist_ok=True)
    return ['-XX:+AutoCreateSharedArchive', f'-XX:SharedArchiveFile={directory / name}.jsa']


def jvm_env(section):
    """The `env` table of a [paper] or [client] config section as strings."""
    return {str(k): str(v) for k, v in (section.get('env') or {}).items()}


def bridge_fps_env(client):
    """FPS / IDLE_FPS / IDLE_AFTER_SECONDS for mcp-bridge.mjs from the [client] config."""
    return {'FPS': str(client.get('fps', 10)), 'IDLE_FPS': str(client.get('idle_fps', 0)),
            'IDLE_AFTER_SECONDS': str(client.get('idle_after_seconds', 15))}


def diff_jars(jars, fresh):
    """Compare recorded jars with fresh sha256 by source: (updated jar list, one line per jar)."""
    updated, lines = [], []
    for jar in jars:
        new = fresh[jar['source']]
        lines.append(f'{jar["name"]}: unchanged' if new == jar['sha256']
                     else f'{jar["name"]}: sha256 {jar["sha256"]} → {new}')
        updated.append({**jar, 'sha256': new})
    return updated, lines


class LogWatch:
    """Incrementally read new complete lines from a growing log file."""

    def __init__(self, path):
        self.path, self.offset, self.buffer = Path(path), 0, ''

    def lines(self):
        try:
            with open(self.path, 'rb') as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        self.offset += len(data)
        text = self.buffer + data.decode('utf-8', 'replace')
        *complete, self.buffer = text.split('\n')
        return complete


def tail(path, n=20):
    try:
        return Path(path).read_text(errors='replace').splitlines()[-n:]
    except OSError:
        return []


def stop_process(proc, grace):
    """SIGTERM the process group, then SIGKILL after grace seconds."""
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


def own_cgroup():
    try:
        rel = Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1]
    except (OSError, IndexError):
        return None
    path = Path('/sys/fs/cgroup' + rel)
    return str(path) if rel.endswith('.service') and path.is_dir() else None


class Supervisor:
    def __init__(self, run_dir):
        self.dir = Path(run_dir)
        self.state = common.read_json(self.dir / 'state.json')
        self.config = common.read_json(self.dir / 'config.json')
        self.args = self.state['args']
        self.procs = {}
        self.stop_reason = None
        self.slot_fd = None
        self.started = time.time()
        self.lock = threading.RLock()  # serialises control requests against each other and teardown
        self.maintenance = False       # a restart is stopping/starting the server on purpose
        self.recordings = {}           # key ('clip' or 'session') -> {proc, path, started, log}
        self.capture = None            # the packet capture running on the camera: {name, only, started}
        self.server_cg = None          # memcap.ServerCgroup, or None: the server runs uncapped
        self.cap_lock = threading.Lock()  # orders setting the cap against lifting it
        self.cap_generation = 0        # bumped on every server boot and stop; stale cap threads quit
        self.probe_failures, self.next_probe = 0, 0
        self.start_fd = None           # the host-wide start-up lock while the server boots
        self.client_mode = bool(self.args.get('client'))  # up --client: the camera for the whole run
        self.camera = lease.CameraLease(self)

    # ---- bookkeeping -------------------------------------------------------------------------
    def log(self, message):
        print(f'{time.strftime("%H:%M:%S")} {message}', flush=True)

    def save(self, **updates):
        self.state.update(updates)
        self.state['updated'] = common.now()
        common.write_json(self.dir / 'state.json', self.state)

    def phase(self, name, message=None):
        self.state.setdefault('timings', {}).setdefault(name, common.now())
        self.log(f'state {name}{": " + message if message else ""}')
        self.save(state=name, message=message)

    def on_signal(self, signum, _frame):
        self.stop_reason = self.stop_reason or f'signal {signal.Signals(signum).name}'

    def stopping(self):
        if self.stop_reason is None and (self.dir / 'requests' / 'stop').exists():
            self.stop_reason = 'stop requested'
        return self.stop_reason is not None

    def wait_for(self, what, timeout, check, proc_names=()):
        """Poll check() until truthy; fail on timeout, a dead process, or a stop request."""
        deadline = time.time() + timeout
        while True:
            result = check()
            if result:
                return result
            for name in proc_names:
                proc = self.procs.get(name)
                if proc is not None and proc.poll() is not None:
                    log = self.dir / name / ('console.log' if name == 'server' else 'launch.log')
                    raise RunFailed(f'{name} exited with code {proc.returncode} while waiting '
                                    f'for {what}', tail(log))
            if self.stopping():
                raise RunFailed(f'{self.stop_reason} while waiting for {what}')
            if time.time() > deadline:
                raise RunFailed(f'timed out after {timeout} s waiting for {what}')
            time.sleep(0.5)

    # ---- phases ------------------------------------------------------------------------------
    def take_slot(self):
        self.phase('queued', 'waiting for a slot')
        result = slots.acquire(self.config, self.state['run_id'], self.args.get('label'),
                               lambda m: self.phase('queued', m), self.stopping,
                               reserve_mb=self.config['limits']['run_reserve_mb'])
        if result is None:
            raise RunFailed(f'{self.stop_reason} while queued')
        slot, self.slot_fd = result
        try:
            ports = slots.ports(self.config, slot)
        except ValueError as e:
            raise RunFailed(str(e))
        busy = [f'{k} {v}' for k, v in ports.items() if not slots.port_free(v)]
        self.save(slot=slot, ports=ports, rcon_password=secrets.token_hex(12))
        if busy:
            raise RunFailed(f'slot {slot} ports already in use on 127.0.0.1: {", ".join(busy)}')
        self.log(f'slot {slot}, ports {ports}')

    def assemble_server(self):
        template = Path(self.state['template'])
        server = self.dir / 'server'
        server.mkdir()
        for entry in template.iterdir():
            name = entry.name
            if name in ('libraries', 'versions', 'cache'):
                (server / name).symlink_to(entry)
            elif name == 'paper.jar':
                os.link(entry, server / name)
            elif name in ('logs', 'boot.log', setup.TEMPLATE_STAMP):
                continue
            elif entry.is_dir():
                shutil.copytree(entry, server / name, symlinks=True)
            else:
                shutil.copy2(entry, server / name)
        self.patch_server_files(server)  # before the overlays: a fixture's own copy of a file wins
        for overlay in self.args.get('overlays') or ([self.args['overlay']] if self.args.get('overlay') else []):
            shutil.copytree(overlay, server, dirs_exist_ok=True, symlinks=True)
        (server / 'plugins').mkdir(exist_ok=True)
        for jar in self.state.get('jars', []):
            shutil.copy2(jar['source'], server / 'plugins' / jar['name'])
        props = server / 'server.properties'
        base = props.read_text() if props.is_file() else ''
        props.write_text(render.render_properties(
            base, render.server_overrides(self.config, self.state['ports'], self.state['rcon_password'])))
        return server

    def patch_server_files(self, server):
        """Apply [server_files."<path>"] (dotted YAML keys) to the run's copy of each file."""
        for rel, values in (self.config.get('server_files') or {}).items():
            path = server / rel
            if not path.is_file():
                self.log(f'server_files: {rel} does not exist; its keys are not applied')
                continue
            text, missing = render.patch_yaml(path.read_text(), values)
            path.write_text(text)
            if missing:
                self.log(f'server_files: {rel} has no {", ".join(missing)}; not applied')

    def take_start_lock(self, report):
        """Wait for a host-wide start-up lock (slots.acquire_start): booting servers must not
        stack their start-up peaks. Released once the memory cap is applied."""
        self.start_fd = slots.acquire_start(self.config, self.state['run_id'], self.args.get('label'),
                                            report, self.stopping)
        if self.start_fd is None:
            raise RunFailed(f"{self.stop_reason} while waiting for another run's start-up")

    def release_start_lock(self, fd=None):
        fd, self.start_fd = (fd, self.start_fd) if fd is not None else (self.start_fd, None)
        slots.release(fd)

    def start_server(self):
        self.take_start_lock(lambda m: self.phase('queued', m))
        self.phase('starting-server')
        self.assemble_server()
        errors = self.boot_server()
        if errors and not self.args.get('allow_plugin_errors'):
            raise RunFailed('plugin errors during startup (see plugin_errors)', errors)
        self.run_ready_commands()

    def boot_server(self):
        """Launch Paper in the assembled server dir and wait for "Done ("; return plugin errors."""
        server = self.dir / 'server'
        fifo = server / 'console.fifo'
        if not fifo.exists():
            os.mkfifo(fifo)
        if getattr(self, 'console_fd', None) is not None:
            os.close(self.console_fd)
        self.console_fd = os.open(fifo, os.O_RDWR)  # held open by us, so the console never sees EOF
        paper = self.config['paper']
        cmd = [setup.java(), f'-Xmx{paper["heap"]}', *paper['jvm_args'],
               *cds_args(paper, f'server-{self.state.get("paper_build")}'),
               f'-Djava.io.tmpdir={self.dir / "tmp"}', '-jar', 'paper.jar', '--nogui']
        if self.server_cg is not None:
            cmd = self.server_cg.launcher() + cmd
        self.cap_generation += 1
        with open(server / 'console.log', 'wb') as out:
            self.procs['server'] = subprocess.Popen(cmd, cwd=server, stdin=self.console_fd, stdout=out,
                                                    stderr=subprocess.STDOUT, start_new_session=True,
                                                    env=dict(os.environ, **jvm_env(paper)))
        self.save(pids={**self.state.get('pids', {}), 'server': self.procs['server'].pid})
        self.check_server_cgroup()
        watch, errors, context = LogWatch(server / 'console.log'), [], [0]
        required = {name: False for name in self.state.get('required_plugins', [])}
        issues = []

        def done():
            for line in watch.lines():
                if PLUGIN_ERROR.search(line):
                    errors.append(line.strip())
                    context[0] = 2  # keep the exception lines that follow, not the stack frames
                    self.save(plugin_errors=errors)
                elif context[0] and line.strip() and not line.startswith(('[', '\tat ', '    at ')):
                    errors.append('  ' + line.strip())
                    context[0] -= 1
                    self.save(plugin_errors=errors)
                elif line.startswith('['):
                    context[0] = 0
                for name in required:
                    if f'[{name}] Enabling {name} v' in line:
                        required[name] = True
                if PLUGIN_ISSUE.search(line):
                    issues.append(line.strip()[:400])
                if 'Done (' in line:
                    return True
            return False
        self.wait_for('"Done (" in the server log', paper['start_timeout'], done, ['server'])
        missing = [name for name, seen in required.items() if not seen]
        if missing:
            errors.append(f'required plugin(s) never logged "Enabling": {", ".join(missing)}')
        self.save(plugin_errors=errors, plugin_log_issues=issues[:200])
        return errors

    # ---- the server's own cgroup and its idle memory cap (see memcap.py) ------------------------
    def setup_server_cgroup(self):
        """Give the server its own cgroup leaf; without one it runs as before, uncapped."""
        cap = memcap.parse_cap(self.config['paper'].get('memory_high'))
        unit = self.state.get('cgroup')
        if not unit or Path(unit).name != f'{self.state["unit"]}.service':
            reason = 'the supervisor is not in its own systemd unit'
        else:
            try:
                self.server_cg = memcap.ServerCgroup.create(unit)
                self.save(server_cgroup=str(self.server_cg.path), memory_cap='off' if cap is None else 'pending')
                return
            except memcap.Unavailable as e:
                reason = str(e)
        self.log(f'server cgroup unavailable ({reason}); the server runs uncapped and status '
                 'shows no server cgroup memory')
        self.save(server_cgroup=None, memory_cap='unavailable')

    def check_server_cgroup(self):
        if self.server_cg is None:
            return
        deadline = time.time() + 5  # the launcher shell joins the leaf, then execs the JVM
        while time.time() < deadline and self.procs['server'].poll() is None:
            try:
                if self.server_cg.holds(self.procs['server'].pid):
                    return
            except OSError:
                break
            time.sleep(0.05)
        self.log('server did not join its cgroup; it runs uncapped')
        self.server_cg = None
        self.save(server_cgroup=None, memory_cap='unavailable')

    def start_memory_cap(self):
        """Apply the cap in the background once the server is ready and the players have joined;
        the start-up lock is released once it is applied (at once when there is no cap)."""
        fd, self.start_fd = self.start_fd, None
        if self.server_cg is None or self.state.get('memory_cap') in ('off', 'lifted', 'unavailable'):
            slots.release(fd)
            return
        threading.Thread(target=self.apply_memory_cap_then_release, args=(self.cap_generation, fd),
                         daemon=True, name='memory-cap').start()

    def apply_memory_cap_then_release(self, generation, fd):
        try:
            self.apply_memory_cap(generation)
        finally:
            slots.release(fd)

    def apply_memory_cap(self, generation):
        """Reclaim the server's cold pages in steps, then set memory.high. The plan (memcap.CapPlan,
        [paper] memory_cap_* keys): wait for the join's allocation burst to settle, reclaim in small
        steps with a pause, down to the cap minus a headroom, stop early when a step frees little,
        and set the cap itself above that, so a later burst (a first use of a code path, a chat
        thread, heap growth) is absorbed below memory.high instead of throttled at it."""
        cap = memcap.parse_cap(self.config['paper'].get('memory_high'))
        plan = memcap.CapPlan.from_config(self.config['paper'], cap)
        started, cg = time.time(), self.server_cg
        try:
            before = cg.current()
            self.save(memory_cap='reclaiming')
            deadline = time.time() + plan.settle_s
            while time.time() < deadline:
                if generation != self.cap_generation:
                    return
                time.sleep(0.25)
            steps = 0
            for _ in range(200):
                if generation != self.cap_generation:
                    return
                current = cg.current() or 0
                amount = memcap.next_reclaim(current, plan.target, plan.step)
                if not amount or not cg.reclaim(amount):
                    break
                steps += 1
                time.sleep(plan.pause_s)
                if not plan.progressed(current, cg.current() or 0, amount):
                    break
            with self.cap_lock:
                if generation != self.cap_generation:
                    return
                cg.set_high(cap << 20)
        except OSError as e:
            self.log(f'memory cap not applied: {e}')
            self.save(memory_cap='unavailable')
            return
        self.probe_failures, self.next_probe = 0, time.time() + PROBE_INTERVAL
        after = cg.current()
        self.log(f'memory cap {cap}M set on the server after {time.time() - started:.1f} s '
                 f'({(before or 0) // 2**20} MB -> {(after or 0) // 2**20} MB in its cgroup, {steps} steps)')
        self.save(memory_cap='capped')
        threading.Thread(target=self.guard_memory_cap, args=(generation,), daemon=True,
                         name='memory-cap-guard').start()

    def guard_memory_cap(self, generation):
        """While this cap stands, raise it whenever the server is throttled at it (memcap.CapGuard)."""
        guard, cg = memcap.CapGuard.from_config(self.config['paper']), self.server_cg
        while generation == self.cap_generation and not self.stopping():
            try:
                full_us, high_events = cg.pressure_sample()
                if guard.throttled(time.time(), full_us, high_events):
                    high, current = cg.high(), cg.current()
                    if high is None or current is None:
                        return
                    new = guard.raised(high, current)
                    with self.cap_lock:
                        if generation != self.cap_generation:
                            return
                        cg.set_high(new)
                    self.log(f'memory cap raised to {new >> 20}M: the server was throttled at '
                             f'{high >> 20}M ({current >> 20} MB in its cgroup)')
                    self.save(memory_cap_raised_mb=new >> 20)
            except OSError:
                return
            time.sleep(0.2)

    def release_memory_cap(self, why):
        """Lift the cap (memory.high max) and stop a running reclaim; True when one was set."""
        with self.cap_lock:
            self.cap_generation += 1
            if self.server_cg is None:
                return False
            try:
                self.server_cg.set_high('max')
            except OSError as e:
                self.log(f'memory cap not lifted ({why}): {e}')
                return False
            return True

    def probe_capped_server(self):
        """While capped, run a console command now and then; two timeouts in a row lift the cap
        for the rest of the run (an unresponsive server is worse than a big one)."""
        if self.state.get('memory_cap') != 'capped' or time.time() < self.next_probe:
            return
        self.next_probe = time.time() + PROBE_INTERVAL
        if getattr(self, 'probe_rcon', None) is None:
            self.probe_rcon = rcon.Connection(self.state['ports']['rcon'], self.state['rcon_password'],
                                              timeout=PROBE_TIMEOUT)
        try:
            self.probe_rcon.command('minecraft:list')
            self.probe_failures = 0
            return
        except TimeoutError:
            self.probe_failures += 1
        except (OSError, rcon.RconError):
            return  # not a slow server: stopping, restarting, or RCON refused
        self.log(f'capped server: console command timed out ({self.probe_failures}/{PROBE_FAILURES})')
        if self.probe_failures >= PROBE_FAILURES and self.release_memory_cap('unresponsive'):
            self.log('memory cap lifted: the server stopped answering while capped; it stays '
                     'uncapped for the rest of the run')
            self.save(memory_cap='lifted')

    def run_ready_commands(self):
        reject = re.compile(self.config['ready']['ready_command_reject'])
        replies = {}
        for command in [*self.config['ready']['commands'], *self.state.get('ready_commands_extra', [])]:
            reply = common.strip_colours(self.rcon(command)).strip()
            replies[command] = reply
            if reject.search(reply):
                raise RunFailed(f'ready command rejected: {command!r}: {reply}')
        self.save(ready_commands=replies)

    def rcon(self, command):
        return rcon.command(self.state['ports']['rcon'], self.state['rcon_password'], command)

    # ---- bot players (lib/players/bot-host.mjs, one process for every bot of the run) ----------
    def start_host(self):
        """Start the bot host in the unit's `players` cgroup leaf and wait until it answers."""
        sock = players.socket_path(self.state)
        sock.unlink(missing_ok=True)
        conf = self.config['players']
        # New runs record the exact installed cache so project profile edits cannot silently
        # change dependencies of a queued/restarted run.
        modules = Path(self.state.get('players_modules') or setup.players_dir(self.config))
        expected = self.state.get('players_lock')
        if expected is not None:
            stamp = modules / '.mc-ai-e2e-installed'
            if modules != common.cache_home() / 'players' / expected or not stamp.is_file() or stamp.read_text().strip() != expected:
                raise RunFailed("the run's pinned bot dependency cache is unavailable or changed")
        env = dict(os.environ, PLAYERS_MODULES=str(modules), PLAYERS_SOCKET=str(sock),
                   MC_VERSION=self.config['minecraft']['version'], VIEW_DISTANCE=str(conf['view_distance']),
                   CHAT_LINES=str(conf['chat_lines']))
        cmd = ['node', f'--max-old-space-size={int(conf["node_heap_mb"])}',
               str(common.LIB_DIR / 'players' / 'bot-host.mjs')]
        if self.server_cg is not None:
            cmd = self.server_cg.launcher('players') + cmd
        with open(self.dir / 'players.log', 'ab') as out:
            self.procs['players'] = subprocess.Popen(cmd, env=env, stdout=out, stderr=subprocess.STDOUT,
                                                     stdin=subprocess.DEVNULL, start_new_session=True)
        self.save(pids={**self.state['pids'], 'players': self.procs['players'].pid})

        def answers():
            try:
                return sock.exists() and players.call(self.state, [{'op': 'ping'}], timeout=10)[0]
            except players.PlayerError:
                return False
        self.wait_for(f'the bot host on {sock}', 30, answers, ['players'])

    def host_running(self):
        proc = self.procs.get('players')
        return proc is not None and proc.poll() is None

    def spawn_bot(self, name, rejoin=False):
        """Connect one bot (rejoin: drop its old connection first); RunFailed on failure."""
        if not self.host_running():
            self.start_host()
        call = {'op': 'rejoin' if rejoin else 'spawn', 'player': name, 'port': self.state['ports']['server']}
        try:
            return players.call(self.state, [call], timeout=self.config['players']['spawn_timeout'] + 15)[0]
        except players.PlayerError as e:
            raise RunFailed(f'bot {name} could not join: {e}', tail(self.dir / 'players.log', 8))

    def spawn_bots(self, rejoin=False):
        for p in players.bots(self.state):
            v = self.spawn_bot(p['name'], rejoin)
            self.log(f'bot {p["name"]} joined in {v.get("spawnMs", v.get("ms"))} ms')

    def op_players(self):
        replies = {}
        for p in players.of(self.state):
            if p.get('op'):
                replies[p['name']] = common.strip_colours(self.rcon(f'minecraft:op {p["name"]}')).strip()
        if replies:
            self.save(op_reply=replies)

    def start_players(self):
        """Every player joins as a bot; `up --client` then gives the first one the camera."""
        if players.bots(self.state):
            self.phase('starting-players')
            self.spawn_bots()
        self.op_players()

    def check_host(self):
        """Restart a bot host that died (at most once per 10 s) and reconnect its bots."""
        proc = self.procs.get('players')
        if proc is None or proc.poll() is None or time.time() - getattr(self, 'host_restart', 0) < HOST_RESTART_PAUSE:
            return
        self.host_restart = time.time()
        self.log(f'bot host exited with code {proc.returncode}; restarting it ({tail(self.dir / "players.log", 3)})')
        try:
            self.start_host()
            self.spawn_bots()
            self.save(host_restarts=self.state.get('host_restarts', 0) + 1)
        except RunFailed as e:
            self.log(f'bot host restart failed: {e.reason}')

    def stop_host(self):
        proc = self.procs.get('players')
        if proc is None or proc.poll() is not None:
            return
        try:
            players.call(self.state, [{'op': 'exit'}], timeout=5)
            proc.wait(timeout=5)
        except (players.PlayerError, subprocess.TimeoutExpired):
            pass
        stop_process(proc, 3)
        players.socket_path(self.state).unlink(missing_ok=True)

    def ctl_player_add(self, req, send):
        if self.state['state'] not in USABLE:
            raise RunFailed(f'run is {self.state["state"]}, not ready')
        if self.state.get('players_problem'):
            raise RunFailed(f'this run cannot take bot players: {self.state["players_problem"]}')
        try:
            name = players.check_name(req.get('name'))
        except players.PlayerError as e:
            raise RunFailed(str(e))
        if any(p['name'].lower() == name.lower() for p in players.of(self.state)):
            raise RunFailed(f'player {name} is already in this run')
        if len(players.of(self.state)) >= int(self.config['server_properties'].get('max-players', 8)):
            raise RunFailed(f'the server takes {self.config["server_properties"]["max-players"]} players '
                            '(server_properties max-players)')
        v = self.spawn_bot(name)
        entry = {'name': name, 'driver': 'bot', 'op': bool(req.get('operator'))}
        self.save(players=[*players.of(self.state), entry])
        if entry['op']:
            self.op_players()
        return {'player': name, 'spawn_ms': v.get('spawnMs'), 'op': entry['op']}

    def ctl_player_remove(self, req, send):
        name = req.get('name')
        entry = next((p for p in players.of(self.state) if p['name'].lower() == str(name).lower()), None)
        if entry is None:
            raise RunFailed(f'no player {name} in this run')
        if entry['driver'] != 'bot':
            raise RunFailed(f'{entry["name"]} is on the camera; `mc-ai-e2e camera <run> off` first')
        try:
            players.call(self.state, [{'op': 'quit', 'player': entry['name']}], timeout=15)
        except players.PlayerError as e:
            self.log(f'player remove {entry["name"]}: {e}')
        self.save(players=[p for p in players.of(self.state) if p is not entry and p['name'] != entry['name']])
        return {'removed': entry['name']}

    def fps_hold(self):
        """Tell the camera's bridge whether a recording runs: it keeps the client at full fps."""
        sock = camera.bridge_path()
        if not self.camera.held or not sock.exists():
            return
        try:
            uds.request(sock, {'fps_hold': bool(self.recordings)}, timeout=30)
        except (uds.ChannelError, ValueError) as e:
            self.log(f'fps hold: bridge unreachable ({e})')

    # ---- control channel (control.sock): requests that must run inside the unit ----------------
    def open_control(self):
        path = self.dir / 'control.sock'
        path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)  # the socket is created 0600
        try:
            sock.bind(str(path))
        finally:
            os.umask(old)
        sock.listen(4)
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
        if req.get('op') == 'camera-on':  # waits for the lease without blocking other requests
            return self.ctl_camera_on(req, send)
        handlers = {'camera-off': self.ctl_camera_off,'record-start': self.ctl_record_start, 'record-stop': self.ctl_record_stop,
                    'packets-start': self.ctl_packets_start, 'packets-stop': self.ctl_packets_stop,
                    'restart': self.ctl_restart, 'player-add': self.ctl_player_add,
                    'player-remove': self.ctl_player_remove}
        handler = handlers.get(req.get('op'))
        if handler is None:
            send({'event': 'result', 'ok': False, 'error': f'unknown op {req.get("op")!r}'})
            return
        if not self.lock.acquire(timeout=5):
            send({'event': 'result', 'ok': False, 'error': 'another control request is running'})
            return
        try:
            if self.stopping():
                raise RunFailed(f'run is stopping ({self.stop_reason})')
            send({'event': 'result', 'ok': True, **handler(req, send)})
        except RunFailed as e:
            send({'event': 'result', 'ok': False, 'error': e.reason, 'lines': e.lines})
        except Exception as e:  # report harness bugs to the caller instead of killing the thread
            self.log(f'control {req.get("op")}: {e.__class__.__name__}: {e}')
            send({'event': 'result', 'ok': False, 'error': f'{e.__class__.__name__}: {e}'})
        finally:
            self.lock.release()

    def ctl_camera_on(self, req, send):
        def report(message):
            send({'event': 'progress', 'message': message})
        try:
            if self.state['state'] not in USABLE:
                raise RunFailed(f'run is {self.state["state"]}, not ready')
            ok, detail = setup.camera_compatibility(self.config)
            if not ok:
                raise RunFailed(detail)
            name = players.find(self.state, req.get('player'))['name']
            wait = req.get('wait_seconds')
            timings = self.camera.on(name, wait_seconds=None if wait is None else float(wait), report=report,
                                     cancelled=self.stopping)
            send({'event': 'result', 'ok': True, 'player': name, 'timings': timings})
        except lease.LeaseTimeout as e:
            send({'event': 'result', 'ok': False, 'code': 75, 'error': str(e)})
        except players.PlayerError as e:
            send({'event': 'result', 'ok': False, 'error': str(e)})
        except RunFailed as e:
            send({'event': 'result', 'ok': False, 'error': e.reason, 'lines': e.lines})
        except Exception as e:
            self.log(f'control camera-on: {e.__class__.__name__}: {e}')
            send({'event': 'result', 'ok': False, 'error': f'{e.__class__.__name__}: {e}'})

    def ctl_camera_off(self, req, send):
        if not self.camera.held:
            raise RunFailed('this run does not have the camera')
        if self.camera.hold and not req.get('force'):
            raise RunFailed('this run was started with --client: it keeps the camera until `down`')
        return self.camera.give_back(req.get('reason') or 'camera off', expired=False)

    def ffmpeg_cmd(self, fps, max_seconds, out):
        # No -nostdin: this static ffmpeg 7.0.2 then ignores SIGINT/SIGTERM and never finalises.
        cmd = [str(common.cache_home() / 'bin' / 'ffmpeg'), '-y', '-hide_banner',
               '-f', 'x11grab', '-draw_mouse', '0', '-framerate', str(fps),
               '-video_size', self.config['client']['resolution'], '-i', self.camera.display()]
        if max_seconds:
            cmd += ['-t', str(max_seconds)]
        return cmd + ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '28', '-pix_fmt', 'yuv420p',
                      '-threads', '2', str(out)]

    def start_recording(self, key, name, fps, max_seconds):
        if not self.camera.display():
            raise RunFailed('this run does not have the camera: `mc-ai-e2e camera <run> on` first')
        evidence = Path(self.state['evidence_dir'])
        evidence.mkdir(parents=True, exist_ok=True)
        out, log = evidence / f'{name}.mp4', self.dir / f'ffmpeg-{key}.log'
        with open(log, 'wb') as f:
            proc = subprocess.Popen(self.ffmpeg_cmd(fps, max_seconds, out), stdout=f,
                                    stderr=subprocess.STDOUT, stdin=subprocess.PIPE,
                                    start_new_session=True)
        time.sleep(0.5)
        if proc.poll() is not None:
            raise RunFailed(f'ffmpeg exited with code {proc.returncode}', tail(log))
        self.recordings[key] = {'proc': proc, 'path': out, 'started': time.time(), 'log': log}
        self.fps_hold()
        self.save(recordings={**self.state.get('recordings', {}),
                              key: {'path': str(out), 'fps': fps, 'max_seconds': max_seconds,
                                    'pid': proc.pid, 'active': True}})
        self.log(f'recording {key} -> {out}')
        return self.recordings[key]

    def stop_recording(self, key):
        """SIGINT ffmpeg so it finalises the mp4; return {path, duration_s, size_bytes}."""
        rec = self.recordings.pop(key, None)
        if rec is None:
            return None
        self.fps_hold()
        proc = rec['proc']
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:  # its interactive quit key, the other clean way out
                    proc.stdin.write(b'q')
                    proc.stdin.flush()
                    proc.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if proc.poll() is None:
                self.log(f'ffmpeg ({key}) did not finalise within 30 s; killing it')
                stop_process(proc, 2)
        times = re.findall(r'time=(\d+):(\d+):([\d.]+)', Path(rec['log']).read_text(errors='replace'))
        duration = (int(times[-1][0]) * 3600 + int(times[-1][1]) * 60 + float(times[-1][2])) if times else None
        size = rec['path'].stat().st_size if rec['path'].is_file() else 0
        info = {'path': str(rec['path']), 'duration_s': duration, 'size_bytes': size,
                'exit_code': proc.returncode}
        self.save(recordings={**self.state.get('recordings', {}), key: {**info, 'active': False}})
        self.log(f'recording {key} stopped: {info}')
        if not size:
            raise RunFailed(f'ffmpeg wrote no video (exit {proc.returncode})', tail(rec['log']))
        return info

    def ctl_record_start(self, req, send):
        if self.state['state'] not in USABLE:
            raise RunFailed(f'run is {self.state["state"]}, not ready')
        name, fps = str(req.get('name', '')), int(req.get('fps') or 10)
        if not re.fullmatch(r'[\w.-]+', name) or name == 'session':
            raise RunFailed(f'bad recording name {name!r}')
        if not 1 <= fps <= 30:
            raise RunFailed('fps must be 1..30')
        active = self.recordings.get('clip')
        if active and active['proc'].poll() is None:
            raise RunFailed(f'already recording {active["path"]}; stop it first')
        if active:  # it reached its -t limit on its own; finalise its bookkeeping
            self.stop_recording('clip')
        rec = self.start_recording('clip', name, fps, int(req.get('max_seconds') or 300))
        return {'path': str(rec['path'])}

    def ctl_record_stop(self, req, send):
        if 'clip' not in self.recordings:
            raise RunFailed('no recording is active')
        return self.stop_recording('clip')

    # ---- packet capture on the camera (capture.py) ----------------------------------------------
    def ctl_packets_start(self, req, send):
        if self.state['state'] not in USABLE:
            raise RunFailed(f'run is {self.state["state"]}, not ready')
        if not self.camera.held:
            raise RunFailed('this run does not have the camera: `mc-ai-e2e camera <run> on` first')
        name = str(req.get('name', ''))
        if not re.fullmatch(r'[\w.-]+', name):
            raise RunFailed(f'bad capture name {name!r}')
        if self.capture:
            raise RunFailed(f'already capturing packets as {self.capture["name"]!r}; stop it first')
        try:
            only = capture.only_list(req.get('only'))
        except ValueError as e:
            raise RunFailed(str(e))
        camera.clear_packet_logs()  # files of an earlier capture that was never collected
        try:
            client.run_script(self.state, 'packets', {'op': 'start'})
        except client.ClientError as e:
            raise RunFailed(f'packets: {e}')
        self.capture = {'name': name, 'only': only, 'started': time.time()}
        path = Path(self.state['evidence_dir']) / f'{name}.packets.log'
        self.save(capture={'name': name, 'only': only, 'path': str(path), 'active': True})
        self.log(f'packet capture {name} started (only {only})')
        return {'path': str(path), 'only': only}

    def ctl_packets_stop(self, req, send):
        if not self.capture:
            raise RunFailed('no packet capture is running')
        return self.stop_capture()

    def stop_capture(self):
        """Turn the logger off and collect its files into the evidence dir; also at the end of the
        lease. Without a reachable client (it died) the files written so far are collected."""
        cap, self.capture = self.capture, None
        if cap is None:
            return None
        try:
            client.run_script(self.state, 'packets', {'op': 'stop'})
        except client.ClientError as e:
            self.log(f'packet capture {cap["name"]}: cannot stop the logger ({e})')
        time.sleep(0.3)  # a packet being written on the network thread
        try:
            names = capture.load_names(self.config)
        except (OSError, ValueError, KeyError) as e:  # a damaged jar or mappings file
            self.log(f'packet capture {cap["name"]}: no Mojang names ({e})')
            names = None
        info = capture.collect(camera.packet_log_dir(), Path(self.state['evidence_dir']) / f'{cap["name"]}.packets.log',
                               names, cap['only'])
        info.update(seconds=round(time.time() - cap['started'], 1), only=cap['only'])
        self.save(capture={**info, 'name': cap['name'], 'active': False})
        self.log(f'packet capture {cap["name"]} stopped: {info["packets"]} packets, {info["size_bytes"]} bytes')
        return info

    def ctl_restart(self, req, send):
        if self.state['state'] not in USABLE:
            raise RunFailed(f'run is {self.state["state"]}, not ready')
        timings, t = {}, time.time()

        def lap(name):
            nonlocal t
            timings[name] = round(time.time() - t, 1)
            t = time.time()
            send({'event': 'progress', 'message': f'{name}: {timings[name]} s'})
        jars = self.state.get('jars', [])
        missing = [j['source'] for j in jars if not Path(j['source']).is_file()]
        if missing:
            raise RunFailed('plugin jar source(s) missing: ' + ', '.join(missing))
        fresh = {j['source']: common.sha256(j['source']) for j in jars}
        self.maintenance = True
        try:
            self.stop_server()
            lap('stop')
            updated, lines = diff_jars(jars, fresh)
            from . import manifest
            updated = [{**j, 'build_commit': manifest.build_commit(j['source'])} for j in updated]
            for jar in updated:
                shutil.copy2(jar['source'], self.dir / 'server' / 'plugins' / jar['name'])
            self.save(jars=updated, plugin_errors=[])
            for line in lines:
                send({'event': 'progress', 'message': line})
            lap('jars')
            self.take_start_lock(lambda m: send({'event': 'progress', 'message': m}))
            lap('start-lock')
            errors = self.boot_server()
            lap('start')
            degraded = bool(errors) and not self.args.get('allow_plugin_errors')
            if degraded:  # the server is up: keep serving the client, but say the run is not clean
                self.save(state='degraded', reason='plugin errors after restart (see mc-ai-e2e log)',
                          reason_lines=errors[-20:])
            self.run_ready_commands()
            lap('ready-commands')
            if self.camera.held:
                self.camera.rejoin()
                lap('camera-rejoin')
            if players.bots(self.state):
                self.spawn_bots(rejoin=True)
                lap('bots')
            self.op_players()
        except BaseException:
            self.release_start_lock()
            raise
        finally:
            self.maintenance = False
        self.save(restarts=self.state.get('restarts', 0) + 1, memory_after_restart=self.memory_snapshot())
        self.start_memory_cap()
        if degraded:
            raise RunFailed('plugin errors after restart; run is degraded (client commands still work)', errors)
        if self.state['state'] == 'degraded':  # a clean restart heals a degraded run
            self.save(state='ready', reason=None, reason_lines=[])
        return {'jars': lines, 'timings': timings, 'total_s': round(sum(timings.values()), 1)}

    # ---- steady state and teardown -----------------------------------------------------------
    def idle_seconds(self):
        try:
            return time.time() - (self.dir / 'heartbeat').stat().st_mtime
        except OSError:
            return 0

    def watch(self):
        limits = self.config['limits']
        idle_max, life_max = limits['idle_timeout_minutes'] * 60, limits['max_lifetime_minutes'] * 60
        while not self.stopping():
            if self.idle_seconds() > idle_max:
                self.stop_reason = f'idle timeout ({limits["idle_timeout_minutes"]} min)'
            elif time.time() - self.started > life_max:
                self.stop_reason = f'max lifetime ({limits["max_lifetime_minutes"]} min)'
            elif self.state['state'] in USABLE and not self.maintenance:
                self.check_host()
                self.camera.check()
                self.probe_capped_server()
                proc = self.procs.get('server')
                if proc is not None and proc.poll() is not None:
                    self.fail(RunFailed(f'server exited with code {proc.returncode}',
                                        tail(self.dir / 'server' / 'console.log')))
            time.sleep(1)

    def fail(self, error):
        self.log(f'failed: {error.reason}')
        for line in error.lines:
            self.log(f'  | {line}')
        self.state.setdefault('timings', {})['failed'] = common.now()
        self.save(state='failed', reason=error.reason, reason_lines=error.lines[-20:], message=None)
        self.free_resources()

    def free_resources(self):
        """A failed run keeps only this supervisor and its run dir (for log/status): stop every
        process now and give the slot back, so a broken run never blocks the next one."""
        self.camera.give_back(f'run failed', expired=False, bot=False)
        for key in list(self.recordings):
            try:
                self.stop_recording(key)
            except RunFailed as e:
                self.log(f'recording {key}: {e.reason}')
        self.stop_host()
        self.stop_server()
        for proc in self.procs.values():
            stop_process(proc, 3)
        self.release_start_lock()
        if self.slot_fd is not None:
            os.close(self.slot_fd)
            self.slot_fd = None
        peak = self.memory_peak()
        self.save(resources_freed=common.now(), slot_released=self.state.get('slot'),
                  memory_peak_mb=peak // 2**20 if peak else None,
                  server_memory_peak_mb=memcap.stats(self.state.get('server_cgroup')).get('peak_mb'))
        self.log('failed run: processes stopped and slot released; run dir kept until down/gc/idle')

    def stop_server(self):
        proc = self.procs.get('server')
        if proc is None or proc.poll() is not None:
            return
        # Saving the world and shutting down touch the whole heap again.
        if getattr(self, 'probe_rcon', None) is not None:
            self.probe_rcon.close()
        if self.release_memory_cap('stop') and self.state.get('memory_cap') in ('capped', 'reclaiming'):
            self.save(memory_cap='released')
        try:
            self.rcon('stop')
        except (OSError, rcon.RconError) as e:
            self.log(f'RCON stop failed ({e}); writing stop to the console')
            try:
                with open(self.dir / 'server' / 'console.fifo', 'w') as f:
                    f.write('stop\n')
            except OSError:
                pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.log('server did not stop within 30 s; terminating')
            stop_process(proc, 5)

    def memory_snapshot(self):
        """Unit memory.current plus the server's and client's resident set, in MiB."""
        out = {}
        try:
            out['unit_current_mb'] = int(Path(self.state['cgroup'], 'memory.current').read_text()) // 2**20
        except (OSError, ValueError, KeyError, TypeError):
            pass
        for name in ('server', 'players'):
            proc = self.procs.get(name)
            pids = [proc.pid] if proc else []
            try:  # portablemc execs java as a child; count the whole process tree
                pids += [int(c) for c in Path(f'/proc/{proc.pid}/task/{proc.pid}/children').read_text().split()]
            except (OSError, ValueError, AttributeError):
                pass
            rss = 0
            for pid in pids:
                try:
                    status = Path(f'/proc/{pid}/status').read_text()
                    rss += int(re.search(r'VmRSS:\s+(\d+)', status).group(1)) // 1024
                except (OSError, AttributeError):
                    pass
            if rss:
                out[f'{name}_rss_mb'] = rss
        cg = memcap.stats(self.state.get('server_cgroup'))
        out.update({f'server_cgroup_{k}': v for k, v in cg.items() if k != 'peak_mb'})
        return out

    def memory_peak(self):
        cg = self.state.get('cgroup')
        try:
            return int(Path(cg, 'memory.peak').read_text()) if cg else None
        except (OSError, ValueError):
            return None

    def teardown(self):
        self.log(f'teardown: {self.stop_reason or "end of run"}')
        self.lock.acquire(timeout=20)  # let a running control request notice the stop first
        if getattr(self, 'control_sock', None) is not None:
            self.control_sock.close()
            (self.dir / 'control.sock').unlink(missing_ok=True)
        self.camera.give_back(f'run stopped', expired=False, bot=False)
        for key in list(self.recordings):
            try:
                self.stop_recording(key)
            except RunFailed as e:
                self.log(f'recording {key}: {e.reason}')
        self.stop_host()
        self.stop_server()
        self.release_start_lock()
        for proc in self.procs.values():
            stop_process(proc, 2)
        peak = self.memory_peak()
        server_peak = memcap.stats(self.state.get('server_cgroup')).get('peak_mb')
        self.state.setdefault('timings', {})['stopped'] = common.now()
        self.save(final_state=self.state['state'], state='stopped', stop_reason=self.stop_reason,
                  memory_peak=peak, memory_peak_mb=peak // 2**20 if peak else None,
                  server_memory_peak_mb=server_peak or self.state.get('server_memory_peak_mb'),
                  message=None)
        evidence = Path(self.state['evidence_dir'])
        evidence.mkdir(parents=True, exist_ok=True)
        for src, name in ((self.dir / 'server' / 'logs' / 'latest.log', 'server.log'),
                          (self.dir / 'players.log', 'players.log')):
            if src.is_file():
                shutil.copy2(src, evidence / name)
        keep = self.args.get('keep') or (self.dir / 'requests' / 'keep').exists()
        self.log(f'teardown complete; evidence {evidence}' + ('; run dir kept' if keep else ''))
        if (self.dir / 'supervisor.log').is_file():
            shutil.copy2(self.dir / 'supervisor.log', evidence / 'supervisor.log')
        shutil.copy2(self.dir / 'state.json', evidence / 'state.json')
        if self.slot_fd is not None:
            os.close(self.slot_fd)
        if not keep:
            shutil.rmtree(self.dir, ignore_errors=True)

    def run(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        self.save(supervisor_pid=os.getpid(), cgroup=own_cgroup())
        self.setup_server_cgroup()
        self.open_control()
        try:
            try:
                self.take_slot()
                self.start_server()
                self.start_players()
                self.start_memory_cap()
                if self.client_mode:  # up --client: the first player keeps the camera until down
                    first = players.of(self.state)[0]['name']
                    self.phase('waiting-camera', f'the camera for {first}')
                    self.camera.on(first, hold=True, report=lambda m: self.phase('waiting-camera', m),
                                   cancelled=self.stopping)
                    if self.args.get('record'):
                        self.start_recording('session', 'session', 5, None)
                self.phase('ready')
                self.save(memory_at_ready=self.memory_snapshot())
            except RunFailed as e:
                self.fail(e)
            except Exception as e:  # keep the unit alive and inspectable on harness bugs too
                self.fail(RunFailed(f'supervisor error: {e.__class__.__name__}: {e}'))
            self.watch()
        finally:
            self.teardown()
        return 0


def main(run_dir):
    return Supervisor(run_dir).run()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
