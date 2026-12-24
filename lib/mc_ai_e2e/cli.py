"""mc-ai-e2e command line: create, drive, inspect and stop local headless test runs."""
import argparse
import contextlib
import glob
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

from . import camera, capture, client, common, conditions, drivers, players, recipes, report, uds

TERMINAL = ('failed', 'stopped')
MCP_CALL = common.LIB_DIR / 'mcp-call.mjs'
SLOW_MCP_MS = 1500


def die(message, code=1):
    print(f'mc-ai-e2e: {message}', file=sys.stderr)
    raise SystemExit(code)


# ---- runs ------------------------------------------------------------------------------------
def run_state(run_dir):
    return common.read_json(Path(run_dir) / 'state.json')


def all_runs():
    out = []
    for d in sorted(common.runs_dir().glob('*/state.json')):
        st = common.read_json(d)
        if st:
            out.append(st)
    return out


def resolve(name, touch=True):
    """Return (run_dir, state) for a run id or a unique live label."""
    d = common.runs_dir() / name
    if not (d / 'state.json').is_file():
        matches = [s for s in all_runs() if s['args'].get('label') == name]
        if len(matches) != 1:
            die(f'no run {name!r}' if not matches else f'label {name!r} is ambiguous; use the run id')
        d = common.runs_dir() / matches[0]['run_id']
    if touch:
        (d / 'heartbeat').touch()
    return d, run_state(d)


def unit_active(state):
    if state.get('supervisor_mode') == 'detached':
        return common.pid_alive(state.get('supervisor_pid'))
    out = subprocess.run(['systemctl', '--user', 'is-active', state['unit']], capture_output=True, text=True)
    return out.stdout.strip() in ('active', 'activating', 'deactivating', 'reloading')


def systemd_user_ok():
    if os.environ.get('MC_AI_E2E_NO_SYSTEMD') == '1':  # force the detached fallback (testing)
        return False
    try:
        return subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True,
                              timeout=10).returncode == 0 and shutil.which('systemd-run') is not None
    except (OSError, subprocess.SubprocessError):
        return False


def memory_current(state):
    try:
        return int(Path(state['cgroup'], 'memory.current').read_text()) // 2**20
    except (OSError, ValueError, KeyError, TypeError):
        return None


def server_memory_row(state):
    """The server's memory for status, in MiB: resident set, its cgroup's usage, compressed
    (zswap) bytes and what they hold uncompressed, the cap in force, and the cap's state."""
    from . import memcap
    cg = memcap.stats(state.get('server_cgroup'))
    pid = state.get('pids', {}).get('server')
    return {'server_rss_mb': memcap.proc_rss_mb(pid) if common.pid_alive(pid) else None,
            'server_cgroup_mb': cg.get('current_mb'), 'server_zswap_mb': cg.get('zswap_mb'),
            'server_zswapped_mb': cg.get('zswapped_mb'), 'server_memory_high_mb': cg.get('high_mb'),
            'memory_cap': state.get('memory_cap')}


def format_server_memory(r):
    if r['server_rss_mb'] is None:
        return ''
    text = f' server={r["server_rss_mb"]}MB'
    if r['server_cgroup_mb'] is not None:
        text += f' zswap={r["server_zswap_mb"]}MB({r["server_zswapped_mb"]}MB raw)'
        text += f' cap={r["server_memory_high_mb"]}MB' if r['server_memory_high_mb'] else ' cap=none'
    return text + f' [{r["memory_cap"]}]' if r['memory_cap'] else text


def launch(run_dir, state, config):
    """Start the supervisor as a transient user service, or detached when systemd is missing."""
    supervise = [sys.executable, str(common.SCRIPT), '_supervise', str(run_dir)]
    log = run_dir / 'supervisor.log'
    limits = config['limits']
    if systemd_user_ok():
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'XDG_RUNTIME_DIR', 'MC_AI_E2E_HOME', 'LANG')
               if k in os.environ}
        cmd = ['systemd-run', '--user', '--collect', '--quiet', f'--unit={state["unit"]}',
               f'--slice={limits["slice"]}', f'--working-directory={run_dir}',
               '-p', f'MemoryMax={limits["run_memory_max"]}', '-p', f'MemoryHigh={limits["run_memory_high"]}',
               '-p', f'CPUWeight={limits["cpu_weight"]}',
               '-p', f'RuntimeMaxSec={int(limits["max_lifetime_minutes"]) * 60 + 120}',
               # mixed: SIGTERM reaches only the supervisor, which stops the server over RCON and
               # copies evidence; whatever is left after TimeoutStopSec is SIGKILLed as a group.
               '-p', 'KillMode=mixed', '-p', 'TimeoutStopSec=45',
               # The supervisor splits its cgroup: the server gets a leaf of its own (memcap.py).
               '-p', 'Delegate=yes',
               '-p', f'StandardOutput=append:{log}', '-p', f'StandardError=append:{log}',
               *[f'--setenv={k}={v}' for k, v in env.items()], '--', *supervise]
        subprocess.run(cmd, check=True)
        state['supervisor_mode'] = 'systemd'
    else:
        with open(log, 'ab') as out:
            proc = subprocess.Popen(supervise, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                    start_new_session=True, cwd=run_dir)
        state['supervisor_mode'] = 'detached'
        state['supervisor_pid'] = proc.pid
    # The supervisor owns state.json from here on; only record the mode in a side file.
    common.write_json(run_dir / 'launch.json', {k: state[k] for k in state
                                                if k in ('supervisor_mode', 'supervisor_pid')})


def phase_seconds(timings):
    order = [k for k in ('created', 'queued', 'starting-server', 'starting-players', 'waiting-camera', 'ready')
             if k in timings]
    out = {a: round(timings[b] - timings[a], 1) for a, b in zip(order, order[1:])}
    if 'ready' in timings:
        out['total'] = round(timings['ready'] - timings['created'], 1)
    return out


def summary(state, run_dir):
    return {'run': state['run_id'], 'label': state['args'].get('label'), 'state': state['state'],
            'slot': state.get('slot'), 'ports': state.get('ports'), 'display': state.get('display'),
            'player': state.get('player'), 'players': players.of(state), 'evidence_dir': str(Path(state['evidence_dir']).resolve()),
            'reason': state.get('reason'),
            'server_dir': str(Path(run_dir) / 'server'), 'phase_seconds': phase_seconds(state.get('timings', {})),
            'plugin_errors': state.get('plugin_errors', []),
            'plugin_log_issues': len(state.get('plugin_log_issues', [])),
            'memory_at_ready': state.get('memory_at_ready')}


def wait_run(run_dir, seconds, quiet=False):
    """Print one line per state change until ready/failed; 0 ready, 1 failed, 75 still waiting."""
    run_dir = Path(run_dir)
    run_id, deadline, last = run_dir.name, time.time() + seconds, None
    while True:
        state = run_state(run_dir)
        if state is None:
            die(f'run {run_id} is gone (see its evidence dir)')
        (run_dir / 'heartbeat').touch()
        line = state['state'] + (f': {state["message"]}' if state.get('message') else '')
        if line != last and not quiet:
            print(f'{run_id} {line}', flush=True)
        last = line
        if state['state'] in ('ready', 'degraded'):
            if not quiet:
                print(json.dumps(summary(state, run_dir)), flush=True)
            return 0, state
        if state['state'] in TERMINAL:
            print(f'{run_id} {state["state"]}: {state.get("reason") or state.get("stop_reason")}')
            for l in state.get('reason_lines') or []:
                print(f'  | {l}')
            return 1, state
        launched = common.read_json(run_dir / 'launch.json', {})
        if launched and state['state'] != 'created' and not unit_active({**state, **launched}):
            die(f'run {run_id}: supervisor is gone while {state["state"]}; see {run_dir}/supervisor.log')
        if time.time() > deadline:
            print(f'{run_id} still {state["state"]} after {seconds} s; resume with: '
                  f'{common.resume_command(["wait", run_id])}')
            return 75, state
        time.sleep(0.5)


# ---- commands --------------------------------------------------------------------------------
def project_or_die(required=True):
    try:
        return common.project_root(required)
    except common.NoProject as e:
        die(str(e))


def project_config():
    """Configuration with the project layer when a project is found; commands that need no
    project still work anywhere."""
    return common.load_config(project_or_die(required=False))


def cmd_setup(a):
    from . import setup  # lazy: keep `mc-ai-e2e mc` start-up light
    setup.setup(project_config(), refresh=a.refresh)
    return 0


def collect_plugins(a, setup, project, config):
    """Resolve --module manifests and --jar/--overlay flags into (jars, overlays, extras)."""
    from . import manifest
    prefix = config.get('project', {}).get('module_prefix', '')
    jars, overlays, problems = [], [], []
    extras = {'manifests': [], 'required_plugins': [], 'ready_commands_extra': [], 'module_memory': []}

    def add(path, kind, module=None, name=None):
        p = Path(path).resolve()
        jars.append({'name': name or p.name, 'sha256': common.sha256(p), 'source': str(p),
                     'kind': kind, **({'module': module} if module else {}),
                     'build_commit': manifest.build_commit(p)})
        declared = manifest.plugin_name(p)  # every installed plugin must log that it enabled
        if declared:
            extras['required_plugins'].append(declared)
    for module in a.module or []:
        try:
            path, m = manifest.load(module, project, prefix)
        except manifest.ManifestError as e:
            problems.append(str(e))
            continue
        extras['manifests'].append(str(path))
        extras['required_plugins'] += manifest.required_plugins(m)
        extras['ready_commands_extra'] += m['ready_commands']
        extras['module_memory'].append({'module': module, 'heap': m['heap'], 'memory_high': m['memory_high']})
        for mod, jar, kind, sources in [(module, m['jar'], 'module', m['sources'])] + [
                (c['module'], c['jar'], 'companion', c['sources']) for c in m['companion']]:
            try:
                add(manifest.built_jar(mod, jar, project, prefix, sources), kind, mod)
            except manifest.ManifestError as e:
                problems.append(f'{module}: {e}')
        for dl in m['download']:
            dest = common.cache_home() / 'plugins' / f'{dl["sha256"]}.jar'
            try:
                setup.fetch(dl['url'], dest, dl['sha256'])  # no network once cached
            except (OSError, SystemExit) as e:
                problems.append(f'{module}: download {dl["name"]}: {e}')
                continue
            add(dest, 'download', name=f'{dl["name"]}.jar')
            jars[-1]['url'] = dl['url']
        if m['overlay']:
            overlay = project / m['overlay']
            if not overlay.is_dir():
                problems.append(f'{path}: overlay is not a directory: {overlay}')
            overlays.append(str(overlay))
    for jar in a.jar or []:
        p = Path(jar).resolve()
        if not p.is_file() or p.suffix != '.jar':
            problems.append(f'not a jar: {jar}')
            continue
        add(p, 'jar')
    for overlay in a.overlay or []:
        if not Path(overlay).is_dir():
            problems.append(f'overlay is not a directory: {overlay}')
        overlays.append(str(Path(overlay).resolve()))
    extras['required_plugins'] = list(dict.fromkeys(extras['required_plugins']))
    names = [j['name'] for j in jars]
    problems += [f'two jars would be installed as {n}' for n in sorted({n for n in names if names.count(n) > 1})]
    if problems:
        die('cannot start the run:\n  ' + '\n  '.join(problems))
    return jars, overlays, extras


def server_memory(config, module_memory):
    """The run's effective [paper] heap and memory_high: the largest of the configuration's and
    the manifests' values (a manifest raises them, never lowers them). Returns (heap,
    memory_high, one line describing both)."""
    from . import memcap
    paper = config['paper']
    heap = memcap.largest_heap([paper['heap']] + [m['heap'] for m in module_memory])
    cap = memcap.largest_cap([paper.get('memory_high')] + [m['memory_high'] for m in module_memory])
    raised = [m['module'] for m in module_memory if (m['heap'] == heap and heap != paper['heap'])
              or (m['memory_high'] == cap and cap != paper.get('memory_high'))]
    parsed = memcap.parse_cap(cap)
    line = (f'server heap {heap}, idle memory cap {memcap.describe(parsed)}'
            + (f' (raised by {", ".join(raised)})' if raised else ''))
    return heap, cap, line


def git_identity(project):
    def git(*args):
        if project is None:
            return None
        try:
            out = subprocess.run(['git', '-C', str(project), *args], capture_output=True,
                                 text=True, timeout=20)
            return out.stdout.strip() if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    status = git('status', '--porcelain')
    return {'commit': git('rev-parse', 'HEAD'), 'branch': git('rev-parse', '--abbrev-ref', 'HEAD'),
            'dirty': None if status is None else bool(status)}


def render_build_identity(identity, state):
    lines = [f'git commit: {identity["commit"]}', f'git branch: {identity["branch"]}',
             f'git dirty: {str(identity["dirty"]).lower()}',
             f'paper: {state.get("paper_build")}', f'bot dependencies: {state.get("players_lock") or "none"}']
    lines += [f'manifest: {m}' for m in state.get('manifests', [])]
    lines += [f'jar: {j["name"]} sha256={j["sha256"]} {j["kind"]} {j.get("module") or j.get("url") or j["source"]}'
              + (f' build-commit={j["build_commit"]}' if j.get('build_commit') else '')
              for j in state['jars']]
    return '\n'.join(lines) + '\n'


def create_run(a):
    from . import setup  # lazy: keep `mc-ai-e2e mc` start-up light
    project = project_or_die(required=bool(a.module))
    config = common.load_config(project)
    if a.client and a.no_client:
        die('--client and --no-client exclude each other', 2)
    if a.client:
        ok, detail = setup.camera_compatibility(config)
        if not ok:
            die(detail, 2)
    if a.record and not a.client:
        die('--record films the real client: add --client', 2)
    problem = common.cache_home_problem()
    if problem:  # before anything is written into the cache home
        die(problem)
    ipc_ok, ipc_detail = uds.availability(common.runs_dir())
    if not ipc_ok:
        die(f'{ipc_detail}; run needs local IPC (no server started)')
    try:
        plan = [] if a.no_client else players.plan(a.player or [config['players']['default']],
                                                   client=a.client, op=a.op)
    except players.PlayerError as e:
        die(str(e), 2)
    jars, overlays, extras = collect_plugins(a, setup, project, config)
    config['paper']['heap'], config['paper']['memory_high'], memory_line = \
        server_memory(config, extras.pop('module_memory'))
    info = setup.setup(config, quiet_if_ready=True, need_players=bool(plan))
    run_id = common.new_run_id()
    run_dir = common.runs_dir() / run_id
    for sub in ('tmp', 'requests'):
        (run_dir / sub).mkdir(parents=True)
    # Without a project (a bare run or selftest outside any checkout) evidence goes to the cache.
    default = (project / 'build' / 'e2e' / 'runs' if project else common.cache_home() / 'evidence') / run_id
    evidence = Path(a.evidence or default).resolve()
    identity = git_identity(project)
    state = {'run_id': run_id, 'state': 'created', 'unit': common.unit_name(run_id),
             'player': plan[0]['name'] if plan else None, 'players': plan, 'jars': jars, **extras,
             'git': identity,
             'paper_build': info['paper_build'], 'paper': info['paper'], 'template': info['template'],
             'players_lock': info.get('players_lock'), 'players_modules': info.get('players_modules'),
             'players_problem': info.get('players_problem'),
             'run_dir': str(run_dir), 'evidence_dir': str(evidence), 'pids': {},
             'server_memory': memory_line,
             'timings': {'created': common.now()},
             'args': {'label': a.name, 'op': a.op, 'no_client': a.no_client, 'client': a.client, 'keep': a.keep,
                      'allow_plugin_errors': a.allow_plugin_errors, 'record': a.record,
                      'modules': a.module or [], 'overlays': overlays}}
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / 'build-identity.txt').write_text(render_build_identity(identity, state))
    common.write_json(run_dir / 'config.json', config)
    common.write_json(run_dir / 'state.json', state)
    (run_dir / 'heartbeat').touch()
    limits = config['limits']
    launch(run_dir, state, {**config, 'limits': limits})
    return run_dir


def cmd_up(a):
    run_dir = create_run(a)
    print(f'{run_dir.name} created ({common.unit_name(run_dir.name)}); '
          f'{run_state(run_dir)["server_memory"]}', flush=True)
    return wait_run(run_dir, a.wait_seconds)[0]


def cmd_wait(a):
    run_dir, _ = resolve(a.run)
    return wait_run(run_dir, a.wait_seconds)[0]


def cmd_status(a):
    from . import slots  # lazy: keep `mc-ai-e2e mc` start-up light
    config = project_config()
    count = max(1, int(config['limits']['slots']))
    slot_rows = []
    for i in range(count):
        h = slots.holder(i)
        slot_rows.append({'slot': i, 'holder': h[0] if h else None, 'label': h[1] if h else None,
                          'held_seconds': round(time.time() - h[2]) if h else None})
    admit, why = slots.admission(config)
    runs = []
    states = [resolve(a.run)[1]] if a.run else all_runs()
    for st in states:
        d = Path(st['run_dir'])
        st = {**st, **common.read_json(d / 'launch.json', {})}
        try:
            idle = round(time.time() - (d / 'heartbeat').stat().st_mtime)
        except OSError:
            idle = None
        runs.append({'run': st['run_id'], 'label': st['args'].get('label'), 'state': st['state'],
                     'reason': st.get('reason'), 'reason_lines': st.get('reason_lines') or [],
                     'evidence_dir': str(Path(st['evidence_dir']).resolve()),
                     'server_dir': str(d / 'server'),
                     'resources_freed': bool(st.get('resources_freed')),
                     'slot': None if st.get('resources_freed') else st.get('slot'),
                     'age_s': round(time.time() - st['timings']['created']), 'idle_s': idle,
                     'memory_current_mb': memory_current(st), **server_memory_row(st),
                     'supervisor': st.get('supervisor_mode'),
                     'alive': unit_active(st), 'ports': st.get('ports'),
                     'players': [f'{p["name"]}({p["driver"]})' for p in players.of(st)]})
    from . import camera
    if a.json:
        print(json.dumps({'slots': slot_rows, 'admission': {'admit': admit, 'detail': why},
                          'camera': camera_status(), 'runs': runs}, indent=2))
        return 0
    for row in slot_rows:
        print(f'slot {row["slot"]}{" (conditional)" if row["slot"] else ""}: ' +
              (f'{row["holder"]}/{row["label"]} for {row["held_seconds"]} s' if row['holder'] else 'free'))
    print(f'extra slot admission: {"admit" if admit else "deny"} ({why})')
    print(camera.describe())
    for r in runs:
        mode = '' if r['supervisor'] == 'systemd' else f' supervisor={r["supervisor"]}'
        print(f'{r["run"]} {r["label"] or "-"} {r["state"]}{" (" + r["reason"] + ")" if r["reason"] else ""} '
              f'slot={r["slot"]} age={r["age_s"]}s idle={r["idle_s"]}s mem={r["memory_current_mb"]}MB'
              f'{format_server_memory(r)}'
              f'{" players=" + ",".join(r["players"]) if r["players"] else ""}'
              f'{"" if r["alive"] else " unit=gone"}{mode}')
        if r['state'] in ('failed', 'degraded'):
            for line in r['reason_lines'][:3]:
                print(f'  | {line[:160]}')
            if len(r['reason_lines']) > 3:
                print(f'  | ... {len(r["reason_lines"]) - 3} more line(s): mc-ai-e2e status {r["run"]} --json')
            if r['resources_freed']:
                print(f'  processes stopped, slot released; log works until down/gc')
    return 0


def server_up(state):
    return bool(state.get('ports')) and common.pid_alive(state.get('pids', {}).get('server'))


LOG_PREFIX = re.compile(r'^\[[\d:]+\] \[([^\]]*?)/(\w+)\]: ?')
# Vanilla parse errors end in "<--[HERE]"; the rest matches what ready_command_reject rejects.
CONSOLE_FAILURE = re.compile(r'<--\[HERE\]|^(Unknown|Incorrect|Invalid|Expected|No (player|entity) was found)'
                             r'|^Can\'t |is not an? \w+\. ', re.I | re.M)


def console_reply(lines, command):
    """Server log lines that followed a console command -> the reply text: log prefixes stripped,
    RCON thread chatter and plugin echoes of the command itself dropped."""
    out = []
    for line in lines:
        m = LOG_PREFIX.match(line)
        if m and m.group(1).startswith('RCON '):
            continue
        text = line[m.end():] if m else line
        if text.rstrip().endswith(f'command=/{command}'):  # e.g. a plugin's command log
            continue
        out.append(common.strip_colours(text).rstrip())
    return '\n'.join(out).strip('\n')


def console_failed(reply):
    return bool(CONSOLE_FAILURE.search(reply or ''))


def console_via_log(run_dir, command, wait):
    """Write the command to the server's console FIFO; return the log lines that follow, until
    0.4 s of quiet after the first line or `wait` seconds without any."""
    log = run_dir / 'server' / 'logs' / 'latest.log'
    start = log.stat().st_size if log.is_file() else 0
    fd = os.open(run_dir / 'server' / 'console.fifo', os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, (command + '\n').encode())
    finally:
        os.close(fd)
    deadline, last_size, last_change, data = time.time() + wait, start, None, b''
    while time.time() < deadline:
        time.sleep(0.1)
        size = log.stat().st_size if log.is_file() else 0
        if size < start:  # rotated by a restart
            start = 0
        if size != last_size:
            last_size, last_change = size, time.time()
        elif last_change and time.time() - last_change >= 0.4:
            break
    with open(log, 'rb') as f:
        f.seek(start)
        data = f.read()
    text = data.decode('utf-8', 'replace')
    return console_reply(text[:text.rfind('\n') + 1].splitlines(), command)


def cmd_console(a):
    from . import rcon  # lazy: keep `mc-ai-e2e mc` start-up light
    run_dir, state = resolve(a.run)
    if not server_up(state):
        die(f'server of run {state["run_id"]} is not up ({state["state"]})')
    tokens, transport = list(a.command), 'rcon' if not state.get('jars') else 'log'
    while tokens and tokens[0] in ('--rcon', '--log'):
        transport = tokens.pop(0)[2:]
    command = ' '.join(tokens).strip().removeprefix('/')
    if not command:
        die('console needs a command', 2)
    # Plugin commands (a plugin's give, list, time, ...) run through Cloud's asynchronous
    # coordinator: their reply arrives after RCON has already answered, so RCON returns nothing.
    # The console FIFO has the same sender semantics and its replies land in the server log.
    if transport == 'rcon':
        try:
            reply = common.strip_colours(rcon.command(state['ports']['rcon'], state['rcon_password'],
                                                      command)).rstrip()
        except (OSError, rcon.RconError) as e:
            die(f'RCON: {e}')
    else:
        reply = console_via_log(run_dir, command, a.wait)
    if reply:
        print(reply)
    else:
        print(f'console: no reply within {a.wait:g} s' if transport == 'log' else
              'console: empty RCON reply (a plugin command answers late; try --log)', file=sys.stderr)
    return 1 if console_failed(reply) else 0


def cmd_log(a):
    run_dir, state = resolve(a.run)
    kind = 'client' if a.client else 'server'
    path = run_dir / kind / 'logs' / 'latest.log'
    if a.client:  # the camera's client log, only while this run has the camera
        from . import camera
        if not camera.holds(state['run_id']):
            die(f'log --client: {client.no_camera(state)}')
        path = camera.home() / 'client' / 'logs' / 'latest.log'
    data = path.read_bytes() if path.is_file() else b''
    marks = common.read_json(run_dir / 'marks.json', {})
    start = marks.get(kind, 0) if a.since_mark else 0
    if start > len(data):  # the log was rotated
        start = 0
    if a.mark and not (a.since_mark or a.grep or a.tail):  # only set the mark
        marks[kind] = len(data)
        common.write_json(run_dir / 'marks.json', marks)
        print('mark set')
        return 0
    lines = data[start:].decode('utf-8', 'replace').splitlines()
    if a.grep:
        rx = re.compile(a.grep)
        lines = [l for l in lines if rx.search(l)]
    if a.tail:
        lines = lines[-a.tail:]
    for line in lines:
        print(line)
    if a.grep and not lines:
        print('no matches')
    if a.mark:
        marks[kind] = len(data)
        common.write_json(run_dir / 'marks.json', marks)
    return 0


def parse_tools(tokens):
    pairs, i = [], 0
    while i < len(tokens):
        name = tokens[i]
        if not re.fullmatch(r'mc_\w+', name):
            die(f'expected a tool name (mc_...), got {name!r}', 2)
        args = {}
        if i + 1 < len(tokens) and not re.fullmatch(r'mc_\w+', tokens[i + 1]):
            try:
                args = json.loads(tokens[i + 1])
            except ValueError as e:
                die(f'bad JSON for {name}: {e}', 2)
            if not isinstance(args, dict):
                die(f'arguments for {name} must be a JSON object', 2)
            i += 1
        pairs.append((name, args))
        i += 1
    return pairs


def guard_tools(pairs, ports, implicit_connect=True):
    """Keep the client on this run's own bridge and server; prepend the implicit mc_connect
    (the persistent bridge keeps its own connection, so it needs none)."""
    for name, args in pairs:
        if name == 'mc_connect':
            if args.setdefault('port', ports['bridge']) != ports['bridge']:
                die(f'mc_connect port {args["port"]} is not this run\'s bridge {ports["bridge"]}')
        if name == 'mc_join_server':
            host, _, port = str(args.get('address', '')).rpartition(':')
            if host not in ('127.0.0.1', 'localhost') or port != str(ports['server']):
                die(f'mc_join_server may only target 127.0.0.1:{ports["server"]}, '
                    f'not {args.get("address")!r}')
    if implicit_connect and (not pairs or pairs[0][0] != 'mc_connect'):
        pairs = [('mc_connect', {'port': ports['bridge']})] + pairs
    return pairs


def bridge_request(pairs, out_dir):
    return {'calls': [{'name': n, 'arguments': a} for n, a in pairs], 'out_dir': str(out_dir)}


def format_bridge_response(response):
    """Render a bridge response like mcp-call.mjs does: (exit code, stdout text, per-tool ms, error)."""
    out, tools = [], []
    for result in response.get('results', []):
        tools.append(int(result.get('ms', 0)))
        for item in result.get('content', []):
            if item.get('type') == 'text':
                out.append(item.get('text', ''))
            elif item.get('type') == 'image':
                out.append(f'[image saved {item.get("file")}]')
            else:
                out.append(json.dumps(item))
    text = ''.join(line + '\n' for line in out)
    return (0 if response.get('ok') else 1), text, tools, response.get('error')


def camera_ports(state):
    """The camera's DebugBridge port and the run's server port: all `mc` may address."""
    from . import camera
    return {'bridge': camera.read_state().get('bridge_port'), 'server': state['ports']['server']}


def call_mcp(state, pairs, out_dir):
    """Call tools through the camera's persistent bridge while this run holds the camera lease;
    return (exit code, stdout text, per-tool ms, wall ms)."""
    try:
        sock = client.bridge_socket(state)
    except client.ClientError as e:
        die(f'mc: {e}')
    started = time.monotonic()
    pairs = guard_tools(pairs, camera_ports(state), implicit_connect=False)
    try:
        response = uds.request(sock, bridge_request(pairs, out_dir), timeout=900)
    except (uds.ChannelError, ValueError) as e:
        die(f'mc: camera bridge: {e}')
    code, text, tools, error = format_bridge_response(response)
    if error:
        print(f'mc: {error}', file=sys.stderr)
    return code, text, tools, (time.monotonic() - started) * 1000


def report_overhead(tools, wall):
    overhead = wall - sum(tools)
    note = ' (above 1.5 s: is the bridge down?)' if overhead > SLOW_MCP_MS else ''
    print(f'mc: {len(tools)} call(s), wall {wall:.0f} ms, tools {sum(tools)} ms, '
          f'overhead {overhead:.0f} ms{note}', file=sys.stderr)
    return overhead


def format_tool_list(tools):
    """One line per tool: name and its arguments, required ones marked with *."""
    return '\n'.join(t['name'] + ''.join(f' {k}*' for k in t.get('required', [])) +
                     ''.join(f' {k}' for k in t.get('optional', [])) for t in tools)


def cmd_mc(a):
    run_dir, state = resolve(a.run)
    client_player_or_die(state, a, 'mc')
    if a.tools == ['--list']:
        try:
            sock = client.bridge_socket(state)
        except client.ClientError as e:
            die(f'mc: {e}')
        try:
            response = uds.request(sock, {'list_tools': True}, timeout=60)
        except (uds.ChannelError, ValueError) as e:
            die(f'bridge: {e}')
        if not response.get('ok'):
            die(f'bridge: {response.get("error")}')
        print(format_tool_list(response['tools']))
        return 0
    code, out, tools, wall = call_mcp(state, parse_tools(a.tools), run_dir / 'tmp' / 'mcp-out')
    sys.stdout.write(out)
    report_overhead(tools, wall)
    return code


# ---- player commands (drivers.py: the bot host or the real client; client.py renders) ---------
def player_of(state, who, run_dir=None):
    try:
        return players.find(state, who)
    except players.PlayerError as e:
        die(str(e))


def player_cmd(fn):
    """Wrap a player command: resolve the run and the player (--as), pick the player's driver,
    turn a ClientError into a one-line exit 1."""
    def run(a):
        run_dir, state = resolve(a.run)
        player = player_of(state, getattr(a, 'as_', None))
        try:
            return fn(a, run_dir, state, drivers.for_player(state, player)) or 0
        except drivers.ClientError as e:
            die(f'{a.cmd}: {e}')
    return run


def print_json(value):
    print(json.dumps(value, ensure_ascii=False))


DEFAULT_WAIT_SCREEN = 5.0
DEFAULT_EXPECT_TIMEOUT = 10.0


def number(text):
    try:
        return float(text)
    except ValueError:
        return None


def split_cmd_flags(tokens, wait=1.5, as_json=False):
    """`cmd <run> <command...>` takes the rest of the line as the command; mc-ai-e2e's own flags are
    still recognised: --op and --as NAME before it, --wait N, --wait-screen [N], --expect RX,
    --timeout S and --json at its end. Returns a dict: command, wait, json, wait_screen (None or
    seconds), expect (None or a regex), timeout, op, as_."""
    tokens, out = list(tokens), {'wait': wait, 'json': as_json, 'wait_screen': None, 'op': False, 'as_': None,
                                 'expect': None, 'timeout': DEFAULT_EXPECT_TIMEOUT}
    while tokens and tokens[0] in ('--op', '--as'):
        if tokens[0] == '--op':
            out['op'] = True
            tokens.pop(0)
        elif len(tokens) < 2:
            die('--as needs a player name', 2)
        else:
            out['as_'] = tokens[1]
            del tokens[:2]
    while tokens:
        if tokens[-1] == '--json':
            out['json'] = True
            tokens.pop()
        elif tokens[-1] == '--wait-screen':
            out['wait_screen'] = DEFAULT_WAIT_SCREEN
            tokens.pop()
        elif len(tokens) >= 2 and tokens[-2] == '--wait-screen' and number(tokens[-1]) is not None:
            out['wait_screen'] = number(tokens[-1])
            del tokens[-2:]
        elif len(tokens) >= 2 and tokens[-2] == '--expect':
            out['expect'] = tokens[-1]
            del tokens[-2:]
        elif len(tokens) >= 2 and tokens[-2] == '--timeout':
            if number(tokens[-1]) is None:
                die(f'cmd: --timeout takes seconds, not {tokens[-1]!r}', 2)
            out['timeout'] = number(tokens[-1])
            del tokens[-2:]
        elif len(tokens) >= 2 and tokens[-2] == '--wait':
            if number(tokens[-1]) is None:
                die(f'cmd: --wait takes seconds, not {tokens[-1]!r}', 2)
            out['wait'] = number(tokens[-1])
            del tokens[-2:]
        else:
            break
    out['command'] = ' '.join(tokens).strip()
    if out['expect'] is not None:
        try:
            re.compile(out['expect'])
        except re.error as e:
            die(f'cmd: --expect {out["expect"]!r}: {e}', 2)
    return out


def expect_reply(driver, v, rx, timeout):
    """cmd --expect: the first chat line, action bar or title matching rx in the command's reply
    `v` or arriving after it, within `timeout` seconds of the command. Returns (match line or None,
    the later chat lines up to it, what did arrive)."""
    for line in v['lines']:
        if rx.search(client.strip(line['text'] if isinstance(line, dict) else line)):
            return None, [], None  # already in the printed reply
    if v.get('actionbar') is not None and rx.search(client.strip(v['actionbar'])):
        return None, [], None
    if v.get('title') and rx.search(' | '.join(client.strip(x) for x in v['title'].values() if x)):
        return None, [], None
    deadline = time.monotonic() + max(0.0, timeout - (v.get('ms') or 0) / 1000)
    later, bar, title = [], None, ''
    while True:
        shown, _ = client.messages_since(driver.chat(chat_history_size(driver))['messages'], v.get('mark'))
        later = [client.strip(m.get('plain')) for m in shown[len(v['lines']):]]
        for i, line in enumerate(later):
            if rx.search(line):
                return line, later[:i], None
        h = driver.hud()
        bar = h.get('actionbar')
        if bar is not None and rx.search(client.strip(bar)):
            return f'actionbar: {client.strip(bar)}', later, None
        title = ' | '.join(client.strip(x) for x in (h.get('title'), h.get('subtitle')) if x)
        if title and rx.search(title):
            return f'title: {title}', later, None
        if time.monotonic() >= deadline:
            return None, later, (f'{len(later) + len(v["lines"])} chat line(s), actionbar '
                                 f'{client.quote(client.strip(bar or ""))}, title {client.quote(title)}')
        time.sleep(0.2)


def player_rcon(state, verb, name):
    """`minecraft:op|deop <player>` over RCON (the vanilla command answers synchronously, plugin
    overrides do not); return the reply."""
    from . import rcon
    try:
        return common.strip_colours(rcon.command(state['ports']['rcon'], state['rcon_password'],
                                                 f'minecraft:{verb} {name}')).strip()
    except (OSError, rcon.RconError) as e:
        die(f'cmd --op: RCON {verb}: {e}')


def format_cmd(v, wait):
    """`cmd` and `say` output: chat lines, then a changed action bar, title and screen."""
    out = [client.strip(l['text'] if isinstance(l, dict) else l) for l in v['lines']]
    if v.get('actionbar') is not None:
        out.append(f'actionbar: {client.strip(v["actionbar"])}')
    if v.get('title'):
        out.append(f'title: {client.strip(v["title"]["title"] or "")}' +
                   (f' | {client.strip(v["title"]["subtitle"])}' if v['title'].get('subtitle') else ''))
    if v.get('screen'):
        out.append('screen closed' if v['screen'].get('closed') else
                   f'screen: {client.quote(v["screen"]["title"] or "")} '
                   f'({v["screen"].get("menuType") or v["screen"].get("cls")})')
    return out


def run_player_command(a, run_dir, state, driver, tokens, say=False):
    f = split_cmd_flags(tokens, a.wait, a.json)
    if f['as_']:
        driver = drivers.for_player(state, player_of(state, f['as_']))
    if not f['command']:
        die(f'{a.cmd} needs {"text" if say else "a command"}', 2)
    name, opped = driver.name, False
    if f['op']:
        reply = player_rcon(state, 'op', name)
        opped = reply.startswith('Made ')  # "Nothing changed. The player already is an operator"
        if not opped and 'already' not in reply:
            die(f'cmd --op: op {name}: {reply or "no reply"}')
    try:
        v = driver.cmd(f['command'], f['wait'], f['json'], f['wait_screen'], say=say)
    finally:
        if opped:
            player_rcon(state, 'deop', name)
    if f['op']:
        print(f'(ran as operator; {"deopped again" if opped else "player stays opped, as before"})',
              file=sys.stderr)
    marks = common.read_json(run_dir / 'marks.json', {})
    marks[f'cmd:{name}'] = v.get('mark')
    common.write_json(run_dir / 'marks.json', marks)
    if f['json'] and f['expect'] is None:
        return print_json(v)
    if f['json']:
        print_json(v)
    else:
        for line in format_cmd(v, f['wait']):
            print(line)
    if f['expect'] is not None:
        hit, later, arrived = expect_reply(driver, v, re.compile(f['expect']), f['timeout'])
        for line in later if arrived is None else []:
            print(line)
        if hit:
            print(hit)
        if arrived is not None:
            for line in later:
                print(line)
            sys.stdout.flush()
            print(f'{a.cmd}: --expect {f["expect"]!r}: no match within {f["timeout"]:g} s (arrived: {arrived})',
                  file=sys.stderr)
            return 1
        return 0
    if say and v.get('echo') is False:
        print(f'say: the message did not come back to {name} within {v.get("echoWaitMs", 0) / 1000:g} s, so it '
              f'may not have been delivered (a chat plugin may reroute it: check `mc-ai-e2e log R --grep`)',
              file=sys.stderr)
        return 1
    if f['wait_screen'] and not (v.get('screen') or {}).get('menuType'):
        print(f'{a.cmd}: no menu opened within {f["wait_screen"]:g} s', file=sys.stderr)
        return 1
    if not v['lines'] and v.get('actionbar') is None and not v.get('title') and not v.get('screen'):
        print(f'{a.cmd}: nothing arrived yet within {f["wait"]:g} s (no chat, action bar or title); a slower '
              f'reply shows later in `mc-ai-e2e chat R --limit 5`; wait for one with `cmd ... --expect RX`', file=sys.stderr)


@player_cmd
def cmd_cmd(a, run_dir, state, driver):
    return run_player_command(a, run_dir, state, driver, a.command)


@player_cmd
def cmd_say(a, run_dir, state, driver):
    return run_player_command(a, run_dir, state, driver, a.text, say=True)


def chat_history_size(driver):
    return 1000 if driver.kind == 'bot' else 100


@player_cmd
def cmd_chat(a, run_dir, state, driver):
    marks = common.read_json(run_dir / 'marks.json', {})
    key = f'chat:{driver.name}'
    size = chat_history_size(driver)
    if a.mark and not a.since_mark:  # only set the mark
        marks[key] = client.chat_mark(driver.chat(1)['messages'])
        common.write_json(run_dir / 'marks.json', marks)
        return print('mark set')
    messages = driver.chat(size if a.since_mark else a.limit, a.json)['messages']
    shown, found = client.messages_since(messages, marks.get(key) if a.since_mark else None)
    if a.since_mark and not found:
        print(f'chat: the mark scrolled out of the last {size} lines; showing all of them', file=sys.stderr)
    if a.json:
        print_json(shown)
    else:
        for m in shown:
            print(client.strip(m.get('plain')))
    if a.mark:
        marks[key] = client.chat_mark(messages)
        common.write_json(run_dir / 'marks.json', marks)


@player_cmd
def cmd_screen(a, run_dir, state, driver):
    v = driver.screen(a.all, a.json)
    if a.json:
        print_json(v)
    else:
        print(client.format_screen(v, collapse=not a.all))
    return 0 if v.get('open') else 1


def click_and_report(a, driver, clicks):
    v = driver.click(clicks)
    if getattr(a, 'json', False):
        return print_json(v)
    print(client.format_changes(v['before'], v['after']))


def slot_args(driver, texts):
    """Slot arguments -> indices; an alias (hotbar:N, inv:N, offhand) is resolved against the
    open menu, which costs one screen read only when an alias is given."""
    screen = driver.screen() if client.needs_screen(texts) else None
    try:
        return [client.resolve_slot(t, screen) for t in texts]
    except ValueError as e:
        die(str(e), 2)


def selector_of(a, what):
    """The menu-item selector of --item/--name/--lore (and --screen as the title), or None;
    a bad id or regex is a usage error."""
    if a.item is None and a.name is None and a.lore is None:
        return None
    try:
        return conditions.Selector(a.item, a.name, a.lore, a.screen)
    except ValueError as e:
        die(f'{what}: {e}', 2)


def click_mode(a, slot):
    return client.click_spec(slot, right=a.right, middle=a.middle, shift=a.shift, double=a.double,
                             drop=a.drop, drop_stack=a.drop_stack, hotbar=a.hotbar,
                             offhand=a.offhand, outside=a.outside)


@player_cmd
def cmd_click(a, run_dir, state, driver):
    sel = selector_of(a, 'click')
    if sel is None:
        if a.screen is not None or a.timeout is not None:
            die('click: --screen and --timeout go with --item, --name or --lore', 2)
        slot = None if a.slot is None else slot_args(driver, [a.slot])[0]
        return click_and_report(a, driver, [click_mode(a, slot)])
    if a.slot is not None or a.outside:
        die('click: give a slot or --item/--name/--lore, not both', 2)
    click_mode(a, 0)  # a bad flag combination fails before any waiting
    return click_item(a, driver, sel, conditions.DEFAULT_TIMEOUT if a.timeout is None else a.timeout)


POLL_SECONDS = 0.2


def pause(deadline):
    """Sleep one poll interval, never past the deadline."""
    time.sleep(max(0.0, min(POLL_SECONDS, deadline - time.monotonic())))


def click_item(a, driver, sel, timeout):
    """Wait for exactly one menu slot matching sel and click it once. More than one match fails
    at once. The click carries a guard (the menu's window, title, revision and size and the stack)
    so the driver sends it only into the menu it was selected in; one it proved unsent selects
    again. --timeout 0 is one look, which may click; with a positive timeout no look starts and
    no click is sent once the deadline has passed."""
    deadline, first, last = time.monotonic() + timeout, True, 'nothing seen'

    def timed_out():
        die(f'click: timed out after {timeout:g} s waiting for {sel.describe()} (last: {last}); nothing clicked')
    while True:
        if not first and time.monotonic() >= deadline:
            timed_out()
        first = False
        screen = driver.screen(revision=True)
        hits, last = sel.find(screen)
        if timeout > 0 and time.monotonic() > deadline:
            if hits:
                last = f'slot {", ".join(str(r["idx"]) for r in hits[:10])} matched after the deadline'
            timed_out()
        if len(hits) > 1:
            die(f'click: {len(hits)} menu slots match {sel.describe()} '
                f'({", ".join(str(r["idx"]) for r in hits[:10])}{", ..." if len(hits) > 10 else ""}); '
                'nothing clicked: narrow it with --item, --name, --lore or --screen, or click a slot')
        if hits:
            row = hits[0]
            guard = {'containerId': screen['containerId'], 'title': screen.get('title'),
                     'revision': screen.get('revision'), 'size': screen.get('size'), 'slot': row['idx'],
                     'item': conditions.fingerprint(row['item'])}
            v = driver.click([click_mode(a, row['idx'])], guard=guard)
            if not v.get('stale'):
                if a.json:
                    return print_json({**v, 'selected': {'slot': row['idx'], 'item': row['item']}})
                print(f'clicked {row["idx"]}: {client.format_item(row["item"])}')
                return print(client.format_changes(v['before'], v['after']))
            last = f'{v["stale"]}; nothing clicked'
        if time.monotonic() >= deadline:
            timed_out()
        pause(deadline)


@player_cmd
def cmd_drag(a, run_dir, state, driver):
    slots = slot_args(driver, [s for s in a.slots.split(',') if s.strip()])
    click_and_report(a, driver, [(s, b, 'QUICK_CRAFT') for s, b in client.drag_clicks(slots, a.right)])


def screen_label(s):
    return f'{s.get("menuType") or s.get("cls")} {client.quote(s.get("title") or "")}'


@player_cmd
def cmd_close(a, run_dir, state, driver):
    v = driver.close()
    if v['after'] is None:
        print(f'closed {screen_label(v["before"])}')
        return 0
    if v['after'] == v['before']:
        die(f'close: {screen_label(v["before"])} is still open')
    print(f'closed {v["before"].get("menuType") or v["before"].get("cls")}; now {screen_label(v["after"])}')


@player_cmd
def cmd_inv(a, run_dir, state, driver):
    v = driver.inv(a.json)
    print_json(v) if a.json else print(client.format_inventory(v))


@player_cmd
def cmd_rejoin(a, run_dir, state, driver):
    address = f'127.0.0.1:{state["ports"]["server"]}'
    started = time.monotonic()
    v = driver.rejoin(a.timeout)
    print(f'rejoined {address} as {driver.name} in {time.monotonic() - started:.1f} s'
          + ('' if v.get('left') else ' (was not connected)'))


def item_target(where):
    """`item` positional words -> (where, slot): cursor | held | offhand | slot N, where N may be
    an alias (hotbar:N, inv:N; `slot` may be left out before one), resolved by the caller."""
    if len(where) == 1 and where[0] in ('cursor', 'held', 'offhand'):
        return where[0], None
    if len(where) == 1 and client.needs_screen(where):
        return 'slot', where[0]
    if len(where) == 2 and where[0] == 'slot' and (re.fullmatch(r'-?\d+', where[1]) or client.needs_screen(where[1:])):
        return 'slot', int(where[1]) if re.fullmatch(r'-?\d+', where[1]) else where[1]
    die(f'item: want cursor, held, offhand, slot N or a slot alias (hotbar:N, inv:N), not {" ".join(where)!r}', 2)


@player_cmd
def cmd_item(a, run_dir, state, driver):
    where, slot = item_target(a.where)
    if isinstance(slot, str):
        if slot == 'offhand':
            where, slot = 'offhand', None
        else:
            slot = slot_args(driver, [slot])[0]
    only = [c if ':' in c else f'minecraft:{c}' for c in a.component] if a.component else None
    v = driver.item(where, slot, only, a.defaults)
    print_json(v) if a.json else print(client.format_item_detail(v, defaults=a.defaults or bool(only)))
    # an absent component is an answer (exit 0); asking a component of no item is not
    return 1 if only and not v.get('item') else 0


@player_cmd
def cmd_hud(a, run_dir, state, driver):
    v = driver.hud(a.json)
    print_json(v) if a.json else print(client.format_hud(v))


@player_cmd
def cmd_hotbar(a, run_dir, state, driver):
    if not 1 <= a.slot <= 9:
        die('hotbar takes 1-9', 2)
    v = driver.hotbar(a.slot - 1)
    print(f'hotbar {v["selected"] + 1}: {client.format_item(v["held"])}')


def expect_kind(a):
    """The one condition of `expect`; a usage error (exit 2) for none, several, or a flag that
    belongs to another one."""
    kinds = [k for k in ('chat', 'actionbar', 'title', 'inv', 'near') if getattr(a, k) is not None]
    if a.no_screen:
        kinds.append('no_screen')
    if a.item is not None or a.name is not None or a.lore is not None:
        kinds.append('menu_item')
    elif a.screen is not None:
        kinds.append('screen')
    if len(kinds) != 1:
        die('expect takes exactly one of --chat, --screen, --no-screen, --actionbar, --title, --inv, --near, '
            'or a menu item (--item, --name, --lore; with --screen for its title)', 2)
    kind = kinds[0]
    if a.count is not None and kind != 'inv':
        die('expect: --count goes with --inv', 2)
    if a.count is not None and a.count < 1:
        die('expect: --count takes a number >= 1', 2)
    if a.tolerance is not None and kind != 'near':
        die('expect: --tolerance goes with --near', 2)
    if kind == 'near' and len(a.near) not in (2, 3):
        die('expect: --near takes X Y Z or X Z', 2)
    return kind


def expect_check(a, kind, run_dir, driver):
    """(what is awaited, check): check() -> (the line to print once it holds or None, what was
    seen last)."""
    if kind in ('chat', 'actionbar', 'title', 'screen'):
        try:
            rx = conditions.regex(f'--{kind}', getattr(a, kind))
        except ValueError as e:
            die(f'expect: {e}', 2)
    if kind == 'chat':
        marks = common.read_json(run_dir / 'marks.json', {})
        since = marks.get(f'cmd:{driver.name}')
        if since is None:  # no command yet: lines from now on
            since = client.chat_mark(driver.chat(1)['messages'])

        def check():
            shown, _ = client.messages_since(driver.chat(chat_history_size(driver))['messages'], since)
            hit = next((m['plain'] for m in shown if rx.search(client.strip(m.get('plain')))), None)
            return (None if hit is None else f'chat: {client.strip(hit)}'), f'{len(shown)} new line(s)'
        return f'a chat line /{rx.pattern}/', check
    if kind in ('screen', 'no_screen'):
        def check():
            s = driver.screen()
            last = screen_label(s) if s.get('open') else 'no screen open'
            if kind == 'no_screen' and not s.get('open'):
                return 'no screen open', last
            if kind == 'screen' and s.get('open') and rx.search(client.strip(s.get('title') or '')):
                return f'screen: {screen_label(s)}', last
            return None, last
        return ('no screen' if kind == 'no_screen' else f'a screen titled /{rx.pattern}/'), check
    if kind == 'actionbar':
        def check():
            value = driver.hud().get('actionbar')
            hit = value is not None and rx.search(client.strip(value))
            return (f'actionbar: {client.strip(value)}' if hit else None), f'actionbar {client.quote(value or "")}'
        return f'an action bar /{rx.pattern}/', check
    if kind == 'title':
        def check():
            h = driver.hud()
            value = ' | '.join(client.strip(x) for x in (h.get('title'), h.get('subtitle')) if x)
            hit = (h.get('title') or h.get('subtitle')) and rx.search(value)
            return (f'title: {value}' if hit else None), f'title {client.quote(value)}'
        return f'a title /{rx.pattern}/', check
    if kind == 'inv':
        try:
            wanted = conditions.item_id(a.inv)
        except ValueError as e:
            die(f'expect: --inv: {e}', 2)
        count = a.count or 1

        def check():
            total, where = conditions.inventory_count(driver.inv(), wanted)
            seen = f'{total} {wanted}' + (f' in {",".join(where)}' if where else '')
            return (f'inventory: {seen}' if total >= count else None), seen
        return f'at least {count} {wanted} in the inventory', check
    if kind == 'near':
        target = (a.near[0], a.near[1] if len(a.near) == 3 else None, a.near[-1])
        tol = 1.0 if a.tolerance is None else a.tolerance

        def check():
            pos = (driver.hud().get('player') or {})
            seen = f'at {conditions.format_pos(pos)}'
            return (f'near: {seen}' if conditions.near(pos, target, tol) else None), seen
        return f'the player within {tol:g} of {conditions.format_target(target)} on each axis', check
    sel = selector_of(a, 'expect')

    def check():
        hits, last = sel.find(driver.screen())
        lines = [f'menu item: {r["idx"]} {client.format_item(r["item"])}' for r in hits]
        return ('\n'.join(lines) if hits else None), last
    return sel.describe(), check


@player_cmd
def cmd_expect(a, run_dir, state, driver):
    """Wait until the condition holds; print what matched; exit 1 on timeout."""
    want, check = expect_check(a, expect_kind(a), run_dir, driver)
    deadline = time.monotonic() + a.timeout
    while True:
        hit, last = check()
        if hit is not None:
            return print(hit)
        if time.monotonic() >= deadline:
            print(f'expect: timed out after {a.timeout:g} s waiting for {want} (last: {last})', file=sys.stderr)
            return 1
        pause(deadline)


def server_ops(run_dir):
    return {e.get('name', '').lower() for e in common.read_json(run_dir / 'server' / 'ops.json', []) or []}


def cmd_player(a):
    run_dir, state = resolve(a.run)
    if a.action in ('add', 'remove'):
        if not a.name:
            die(f'player {a.action} needs a name', 2)
        if a.action == 'add':
            try:
                players.check_name(a.name)
            except players.PlayerError as e:
                die(str(e), 2)
        r = control(run_dir, state, {'op': f'player-{a.action}', 'name': a.name, 'operator': a.op})
        if r.get('ok'):
            print(f'added {r["player"]} (bot, joined in {r["spawn_ms"]} ms{", operator" if r.get("op") else ""})'
                  if a.action == 'add' else f'removed {r["removed"]}')
        return 0 if r.get('ok') else 1
    rows, online = [], {}
    if players.bots(state):
        try:
            online = {p['name'].lower(): p for p in players.call(state, [{'op': 'list'}], timeout=15)[0]}
        except players.PlayerError as e:
            print(f'player list: {e}', file=sys.stderr)
    ops = server_ops(run_dir)
    for p in players.of(state):
        row = {'name': p['name'], 'driver': p['driver'], 'operator': p['name'].lower() in ops}
        if p['driver'] == 'bot':
            info = online.get(p['name'].lower(), {})
            row.update(online=bool(info.get('online')), position=info.get('position'), reason=info.get('reason'),
                       offline_for_s=info.get('endedAgoS'))
        else:
            try:
                h = drivers.for_player(state, p).hud()['player']
                row.update(online=True, position={k: h.get(k) for k in ('x', 'y', 'z', 'dimension')}, reason=None)
            except drivers.ClientError as e:
                row.update(online=False, position=None, reason=str(e))
        rows.append(row)
    if a.json:
        return print_json(rows) or 0
    for r in rows:
        pos = r['position']
        where = f'{pos["x"]:.1f} {pos["y"]:.1f} {pos["z"]:.1f} {pos["dimension"]}' if pos else '-'
        why = r.get('reason') and (r['reason'] + (f', {r["offline_for_s"]} s ago' if r.get('offline_for_s') is not None
                                                  else ''))
        print(f'{r["name"]} {r["driver"]} {"online" if r["online"] else "offline"}'
              f' {"op" if r["operator"] else "not-op"} {where}' + (f' ({why})' if why else ''))
    return 0


def client_player_or_die(state, a, what):
    """The player a client-only command (shot, record, mc) acts for: --as, else the run's
    client player; exit 1 with how to get a real client when that player has none."""
    who = getattr(a, 'as_', None)
    player = player_of(state, who) if who else (players.client_player(state) or player_of(state, None))
    try:
        drivers.needs_client(state, player, what)
    except drivers.ClientError as e:
        die(f'{what}: {e}')
    return player


@player_cmd
def cmd_run(a, run_dir, state, driver):
    params = {}
    for kv in a.params:
        key, sep, value = kv.partition('=')
        if not sep or not re.fullmatch(r'[A-Za-z_]\w*', key):
            die(f'run: expected key=value, got {kv!r}', 2)
        params[key] = client.parse_param(value)
    timeout_ms = a.timeout_ms
    if timeout_ms is None and isinstance(params.get('timeoutMs'), int):  # a script that waits itself
        timeout_ms = params['timeoutMs'] + 5000
    printed, v = driver.run_recipe(a.script, params, timeout_ms=timeout_ms, as_json=a.json)
    if printed:
        print(printed)
    if v is not None:
        print(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
    if isinstance(v, dict) and v.get('ok') is False:
        return 1


@player_cmd
def cmd_look(a, run_dir, state, driver):
    v = driver.look()
    print_json(v) if a.json else print(recipes.fmt_hit(v))


@player_cmd
def cmd_entities(a, run_dir, state, driver):
    v = driver.entities(a.range, recipes.ns(a.type) if a.type else None)
    if a.json:
        return print_json(v)
    if not v['entities']:
        print(f'no entities within {a.range:g} blocks of {recipes.fmt_pos(v["pos"])}')
    for e in v['entities']:
        parts = [str(e['id']), e['type']] + ([f'"{e["name"]}"'] if e.get('name') else [])
        parts.append(f'at {recipes.fmt_pos(e["pos"])} ({e["distance"]:g} m)')
        if e.get('health') is not None:
            parts.append(f'health {e["health"]:g}')
        if e.get('item'):
            parts.append(f'item {recipes.fmt_item(e["item"])}')
        parts += [f'{h["slot"]} {recipes.fmt_item(h["item"])}' for h in e.get('held') or []]
        print(' '.join(parts))


@player_cmd
def cmd_block(a, run_dir, state, driver):
    v = driver.block(a.x, a.y, a.z)
    if a.json:
        return print_json(v)
    line = f'{recipes.fmt_pos(v["pos"])} {v["state"]}'
    sign = v.get('sign')
    if sign:
        line += ' front: ' + ' | '.join(sign['front']) + (' back: ' + ' | '.join(sign['back']) if any(sign['back']) else '') + (
            ' (waxed)' if sign.get('waxed') else '')
    elif v.get('blockEntity'):
        line += f' block entity: {", ".join(v["blockEntity"])}'
    print(line)


def take_shot(run_dir, state, name, downscale, quality):
    """Screenshot through the camera into the run's evidence dir; the copy the client keeps in
    the camera's own tmp dir is deleted."""
    from . import camera
    out_dir = run_dir / 'tmp' / f'shot-{time.time_ns()}'
    started = time.time()
    code, out, tools, wall = call_mcp(state, [('mc_screenshot', {'downscale': downscale,
                                                                   'quality': quality})], out_dir)
    camera_tmp = camera.home() / 'tmp'
    leftovers = [p for p in glob.glob(str(camera_tmp / 'debugbridge-screenshot-*.jpg'))
                 if os.path.getmtime(p) >= started - 1]
    if code:
        die(f'mc_screenshot failed: {out.strip()}')
    images = sorted(glob.glob(str(out_dir / '*'))) or sorted(leftovers, key=os.path.getmtime)
    if not images:
        die(f'no screenshot produced; tool said: {out.strip()[:300]}')
    evidence = Path(state['evidence_dir'])
    evidence.mkdir(parents=True, exist_ok=True)
    dest = evidence / f'{name}.jpg'
    shutil.move(images[-1], dest)
    shutil.rmtree(out_dir, ignore_errors=True)
    for stale in leftovers:
        Path(stale).unlink(missing_ok=True)
    return dest, tools, wall


def camera_on(run_dir, state, who, wait_seconds):
    """Ask the run's supervisor for the camera; (exit code, result). 75: still leased elsewhere."""
    started = time.time()
    r = control(run_dir, state, {'op': 'camera-on', 'player': who, 'wait_seconds': wait_seconds},
                timeout=wait_seconds + 900)
    if r.get('ok'):
        t = r.get('timings') or {}
        if t.get('already'):
            print(f'camera: {r["player"]} already has the camera')
        else:
            print(f'camera: {r["player"]} is on the camera after {time.time() - started:.1f} s {json.dumps(t)}',
                  flush=True)
        return 0, r
    if r.get('code') == 75:
        print(f'mc-ai-e2e: resume with: {common.resume_command(invoked_args)}', file=sys.stderr)
        return 75, r
    return 1, r


def camera_off(run_dir, state, quiet=False):
    started = time.time()
    r = control(run_dir, state, {'op': 'camera-off'})
    if r.get('ok') and not quiet:
        print(f'camera: {r.get("was")} is back on its bot after {time.time() - started:.1f} s'
              + (f' (bot joined in {r["bot_join_ms"]} ms)' if r.get('bot_join_ms') else ''))
    return 0 if r.get('ok') else 1


def lease_wait_seconds(a):
    return a.wait_seconds if a.wait_seconds is not None else int(project_config()['camera']['lease_wait_seconds'])


def run_subcommand(argv):
    """Run one mc-ai-e2e subcommand in this process; its exit code."""
    keep = common.project_option
    try:
        return main((['--project', keep] if keep else []) + argv) or 0
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1
    finally:
        common.project_option = keep


def cmd_shot(a):
    from . import camera
    if not re.fullmatch(r'[\w.-]+', a.name):
        die(f'bad shot name {a.name!r}', 2)
    run_dir, state = resolve(a.run)
    player = player_of(state, a.as_) if a.as_ else (players.client_player(state) or player_of(state, None))
    try:
        steps = [(text, camera.parse_do(text, state['run_id'], player['name'])) for text in a.do or []]
    except ValueError as e:
        die(f'shot: {e}', 2)
    one_shot = player['driver'] != 'client'
    if one_shot:
        if players.client_player(state):
            die(f'shot: the camera shows {players.client_player(state)["name"]} of this run; '
                f'use --as {players.client_player(state)["name"]} or `camera {a.run} off` first')
        code, _ = camera_on(run_dir, state, player['name'], lease_wait_seconds(a))
        if code:
            return code
    try:
        for text, argv in steps:
            print(f'shot: --do {text}', file=sys.stderr, flush=True)
            code = run_subcommand(argv)
            if code:
                die(f'shot: step {text!r} failed (exit {code}); no picture taken')
        state = run_state(run_dir)
        if a.hover is not None:
            try:
                drivers.for_player(state, player_of(state, player['name'])).run_recipe('hover', {'slot': a.hover})
            except drivers.ClientError as e:
                die(f'shot: --hover {a.hover}: {e}')
        dest, _, _ = take_shot(run_dir, state, a.name, a.downscale, a.quality)
        print(dest)
    finally:
        if one_shot:
            camera_off(run_dir, run_state(run_dir), quiet=True)
    return 0


# `do` steps: every player subcommand (the shot --do set plus the bot world reads), and the
# run-level `console` and `log`, which take no player.
DO_PLAYER_STEPS = ('cmd', 'say', 'chat', 'screen', 'click', 'drag', 'close', 'inv', 'item', 'hud', 'hotbar',
                   'expect', 'run', 'look', 'entities', 'block', 'rejoin', 'hover', 'mc')
DO_RUN_STEPS = ('console', 'log')


def verbatim_words(text):
    """Words of a command typed in chat: quotes stay as typed (NBT, JSON text), except around the
    value of a trailing --expect."""
    words = shlex.split(text, posix=False)
    for i in range(1, len(words)):
        w = words[i]
        if words[i - 1] == '--expect' and len(w) >= 2 and w[0] == w[-1] and w[0] in '\'"':
            words[i] = w[1:-1]
    return words


def do_argv(step, run, player):
    """One `do` step -> the mc-ai-e2e argv it runs. Commands (cmd, say, console) keep their quotes
    as typed. Raises ValueError."""
    from . import camera
    head, _, rest = step.strip().partition(' ')
    try:
        if head in DO_RUN_STEPS:
            return [head, run, *(verbatim_words(rest) if head == 'console' else shlex.split(rest))]
        if head in ('cmd', 'say'):
            argv = camera.parse_do(head, run, player, allowed=DO_PLAYER_STEPS, label='do')
            words = verbatim_words(rest)
            if '--as' in words:
                raise ValueError(f'do {step!r}: the steps act as one player; give --as before the steps')
            return argv + words
    except ValueError as e:
        raise ValueError(f'do {step!r}: {e}') if 'do ' not in str(e) else e
    return camera.parse_do(step, run, player, allowed=DO_PLAYER_STEPS + DO_RUN_STEPS, label='do')


def cmd_do(a):
    run_dir, state = resolve(a.run)
    player = player_of(state, a.as_)
    try:
        if a.report is not None:
            report.paths(state['evidence_dir'], a.report)
        steps = [(text, do_argv(text, state['run_id'], player['name'])) for text in a.steps]
    except ValueError as e:
        die(f'do: {e}', 2)
    results, started, t0 = [], report.now(), time.monotonic()
    try:
        code = run_steps(steps, results)
    except BaseException:  # an interrupted do still leaves its report; the interruption goes on
        if a.report is not None:
            save_do_report(a, state, player, steps, results, started, t0)
        raise
    if a.report is not None and not save_do_report(a, state, player, steps, results, started, t0) and not code:
        code = 1
    return code


def step_label(argv):
    """A `do` step's report name, from its parsed argv (the run and --as left out)."""
    head = argv[0]
    return report.label(head, argv[2:] if head in DO_RUN_STEPS else argv[4:])


def run_steps(steps, results):
    """Run `do` steps in order until one fails; append {step (its report label), status, exit,
    seconds[, note]} per step run; the failing step's exit code, else 0."""
    for i, (text, argv) in enumerate(steps):
        print(f'# {text}', flush=True)
        step_t0, code, note = time.monotonic(), None, None
        try:
            code = run_subcommand(argv)
        except KeyboardInterrupt:
            code, note = 130, 'interrupted'
            raise
        except BaseException as e:
            code, note = 1, f'error: {type(e).__name__}'
            raise
        finally:
            sys.stdout.flush()
            results.append({'step': step_label(argv), 'status': 'failed' if code else 'passed', 'exit': code,
                            'seconds': round(time.monotonic() - step_t0, 3), **({'note': note} if note else {})})
        if code:
            left = len(steps) - i - 1
            print(f'do: step {i + 1} failed (exit {code})' + (f'; {left} later step(s) not run' if left else ''),
                  file=sys.stderr)
            return code
    return 0


def save_do_report(a, state, player, steps, results, started, t0):
    """Write the --report files (later steps skipped); False, with the reason on stderr, if not."""
    done = len(results)
    last = results[-1] if results else None
    how = 'was interrupted' if last and last.get('note') == 'interrupted' else 'failed'
    rows = results + [{'step': step_label(argv), 'status': 'skipped', 'reason': f'not run: step {done} {how}'}
                      for _, argv in steps[done:]]
    doc = report.document(a.report, state['run_id'], player['name'], rows, started, time.monotonic() - t0,
                          last['exit'] if last else 0)
    try:
        paths = report.save(state['evidence_dir'], a.report, doc)
    except OSError as e:
        print(f'do: report {a.report!r} not written: {e}', file=sys.stderr)
        return False
    print(f'do: report {paths[0]} {paths[1]}', file=sys.stderr)
    return True


def camera_status():
    from . import camera
    st = camera.read_state()
    active = camera.unit_active()
    return {'unit': camera.UNIT, 'active': active, 'state': st.get('state') if active else 'stopped',
            'name': st.get('name'), 'lease': camera.lease_holder(), 'waiters': camera.waiters(),
            'memory': camera.memory(st) if active else {}, 'timings': st.get('timings'),
            'generation': st.get('generation'), 'client_restarts': st.get('client_restarts'),
            'parked_memory': st.get('parked_memory')}


def cmd_camera(a):
    from . import camera
    if a.target in ('status', 'stop') and a.action is None:
        if a.target == 'status':
            if a.json:
                return print_json(camera_status()) or 0
            print(camera.describe())
            st = camera.read_state()
            if camera.unit_active() and st.get('timings'):
                print(f'camera timings: {json.dumps(st["timings"])}')
            return 0
        if not camera.unit_active():
            print('camera: stopped')
            return 0
        h = camera.lease_holder()
        if h and not a.force:
            die(f'camera stop: leased to {camera.describe_holder(h)}; `camera <run> off` first (or --force)')
        subprocess.run(['systemctl', '--user', 'stop', camera.UNIT], capture_output=True)
        print('camera: stopped')
        return 0
    if a.action not in ('on', 'off'):
        die('camera <run> on [--as NAME] | camera <run> off | camera status | camera stop', 2)
    run_dir, state = resolve(a.target)
    if a.action == 'on':
        return camera_on(run_dir, state, a.as_, lease_wait_seconds(a))[0]
    return camera_off(run_dir, state)


@player_cmd
def cmd_hover(a, run_dir, state, driver):
    drivers.needs_client(state, driver.player, 'hover')
    slot = slot_args(driver, [a.slot])[0]
    _, v = driver.run_recipe('hover', {'slot': slot})
    print(f'hovering slot {slot}: {client.format_item(v.get("item"))}')


def control(run_dir, state, message, timeout=900):
    """Send one request to the supervisor's control channel; print progress; return the result."""
    sock = Path(run_dir) / 'control.sock'
    if not sock.exists():
        die(f'run {state["run_id"]} has no control channel ({state["state"]})')
    result = None
    try:
        for m in uds.exchange(sock, message, timeout):
            if m.get('event') == 'progress':
                print(m['message'], flush=True)
            else:
                result = m
    except (uds.ChannelError, ValueError) as e:
        die(f'control channel: {e}')
    if not result.get('ok'):
        print(f'mc-ai-e2e: {result.get("error")}', file=sys.stderr)
        for line in result.get('lines') or []:
            print(f'  | {line}', file=sys.stderr)
    return result


def cmd_record(a):
    run_dir, state = resolve(a.run)
    client_player_or_die(state, a, 'record')
    if a.action == 'start':
        if not a.name or not re.fullmatch(r'[\w.-]+', a.name):
            die('record start needs a name ([A-Za-z0-9_.-])', 2)
        r = control(run_dir, state, {'op': 'record-start', 'name': a.name, 'fps': a.fps,
                                     'max_seconds': a.max_seconds})
        if r.get('ok'):
            print(f'recording {r["path"]} at {a.fps} fps (max {a.max_seconds} s)')
    else:
        r = control(run_dir, state, {'op': 'record-stop'})
        if r.get('ok'):
            dur = r.get('duration_s')
            print(f'{r["path"]} {dur if dur is None else round(dur, 1)} s {r["size_bytes"]} bytes')
    return 0 if r.get('ok') else 1


def cmd_packets(a):
    run_dir, state = resolve(a.run)
    client_player_or_die(state, a, 'packets')
    if a.action == 'start':
        if not a.name or not re.fullmatch(r'[\w.-]+', a.name):
            die('packets start needs a name ([A-Za-z0-9_.-])', 2)
        try:
            only = capture.only_list(a.only)
        except ValueError as e:
            die(f'packets: {e}', 2)
        r = control(run_dir, state, {'op': 'packets-start', 'name': a.name, 'only': only})
        if r.get('ok'):
            print(f'capturing packets to {r["path"]}' + (f' (only {", ".join(r["only"])})' if r['only'] else ''))
    else:
        r = control(run_dir, state, {'op': 'packets-stop'})
        if r.get('ok'):
            print(capture.format_summary(r))
    return 0 if r.get('ok') else 1


@player_cmd
def cmd_reload(a, run_dir, state, driver):
    drivers.needs_client(state, driver.player, 'reload')
    pack = None
    if a.pack:
        try:
            pack = capture.install_pack(state['run_id'], Path(a.pack).expanduser(), camera.packs_dir())
        except (ValueError, OSError) as e:
            die(f'reload: {e}', 2)
    log = camera.client_dir() / 'logs' / 'latest.log'
    offset = capture.log_size(log)
    _, v = driver.run_recipe('reload', {'pack': pack, 'timeoutMs': int(a.timeout * 1000)},
                             timeout_ms=int(a.timeout * 1000) + 5000)
    problems = capture.problems_since(log, offset)
    if a.json:
        print_json({**v, 'problems': problems})
    else:
        print(f'reloaded in {v["ms"]} ms; packs: {capture.pack_summary(v["selected"])}; '
              f'client pack format {v.get("packFormat")}')
        for line in problems:
            print(f'  | {line}')
    if pack and not v.get('packActive'):
        sys.stdout.flush()
        print(f'reload: {pack} did not load (the client dropped its packs; see the lines above or '
              f'`log {state["run_id"]} --client --grep ERROR`)', file=sys.stderr)
        return 1
    return 0


def cmd_restart(a):
    run_dir, state = resolve(a.run)
    started = time.time()
    r = control(run_dir, state, {'op': 'restart'})
    if r.get('ok'):
        print(f'restart: {json.dumps(r["timings"])} total {r["total_s"]} s '
              f'(wall {time.time() - started:.1f} s)')
    return 0 if r.get('ok') else 1


def stop_run(run_dir, keep=False):
    """Stop one run and wait for its teardown; return the final state (from the evidence dir)."""
    state = {**run_state(run_dir), **common.read_json(run_dir / 'launch.json', {})}
    if keep:
        (run_dir / 'requests' / 'keep').touch()
    if state.get('supervisor_mode') == 'detached':
        (run_dir / 'requests' / 'stop').touch()
        pid = state.get('supervisor_pid')
        if common.pid_alive(pid):
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 60
        while common.pid_alive(pid) and time.time() < deadline:
            time.sleep(0.5)
    else:
        subprocess.run(['systemctl', '--user', 'stop', state['unit']], capture_output=True)
    if run_dir.is_dir() and not unit_active(state):
        return orphan_teardown(run_dir, state, keep)
    final = common.read_json(Path(state['evidence_dir']) / 'state.json') or run_state(run_dir) or state
    return final


def orphan_teardown(run_dir, state, keep=False):
    """A run whose supervisor was killed (SIGKILL, OOM) never tore down: systemd stopped its
    processes with the unit, so keep its logs as evidence, mark it stopped, and drop the run dir."""
    evidence = Path(state['evidence_dir'])
    evidence.mkdir(parents=True, exist_ok=True)
    for src, name in ((run_dir / 'server' / 'logs' / 'latest.log', 'server.log'),
                      (run_dir / 'players.log', 'players.log'), (run_dir / 'supervisor.log', 'supervisor.log')):
        if src.is_file():
            shutil.copyfile(src, evidence / name)
    final = {**state, 'state': 'stopped', 'stop_reason': 'its supervisor was gone; torn down by down'}
    common.write_json(evidence / 'state.json', final)
    if not keep:
        shutil.rmtree(run_dir, ignore_errors=True)
    return final


def cmd_down(a):
    if a.all:
        targets = [Path(s['run_dir']) for s in all_runs()
                   if unit_active({**s, **common.read_json(Path(s['run_dir']) / 'launch.json', {})})]
    elif a.run:
        targets = [resolve(a.run)[0]]
    else:
        die('down needs a run or --all', 2)
    for run_dir in targets:
        final = stop_run(run_dir, a.keep)
        print(f'{final["run_id"]} {final["state"]}: evidence {final["evidence_dir"]} '
              f'peak {final.get("memory_peak_mb")} MB (server {final.get("server_memory_peak_mb")} MB)')
    return 0


def cmd_gc(a):
    removed = 0
    for st in all_runs():
        d = Path(st['run_dir'])
        st = {**st, **common.read_json(d / 'launch.json', {})}
        # a just-created run may not have started its unit yet
        young = st['state'] == 'created' and time.time() - st['timings']['created'] < 60
        if st['state'] == 'failed' and unit_active(st):  # resources already freed; drop the rest
            stop_run(d)
        if not young and not unit_active(st):
            shutil.rmtree(d, ignore_errors=True)
            print(f'removed {d}')
            removed += 1
    print(f'gc: removed {removed} run dir(s)')
    return 0


def version_of(cmd, pattern):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(pattern, out.stdout + out.stderr)
    return int(m.group(1)) if m else None


def cmd_doctor(a):
    from . import setup, slots  # lazy: keep `mc-ai-e2e mc` start-up light
    config, problems = project_config(), []
    checks = []
    java_ok, java_detail = setup.java_compatibility(config)
    checks.append(('java version', java_ok, java_detail))
    if config['camera'].get('enabled', True):
        checks.append(('Xvfb', shutil.which('Xvfb') is not None, shutil.which('Xvfb') or 'missing'))
        camera_ok, camera_detail = setup.camera_compatibility(config)
        checks.append(('camera version', camera_ok, camera_detail))
    else:
        checks.append(('camera', True, 'disabled (bot-only)'))
    nv = version_of(['node', '--version'], r'v(\d+)')
    checks.append(('node >= 20', nv is not None and nv >= 20, f'node {nv}'))
    sd = systemd_user_ok()
    if sd:
        probe = subprocess.run(['systemd-run', '--user', '--quiet', '--collect', '--wait',
                                f'--slice={config["limits"]["slice"]}', '/bin/true'],
                               capture_output=True, text=True, timeout=30)
        sd = probe.returncode == 0
    checks.append(('systemd-run --user services', sd, 'ok' if sd else 'unavailable: runs fall back to a detached supervisor'))
    llvm = glob.glob('/usr/lib/*/dri/swrast_dri.so') + glob.glob('/usr/lib/*/libgallium*.so') + \
        glob.glob('/usr/lib/*/dri/libdril_dri.so')
    if config['camera'].get('enabled', True):
        checks.append(('Mesa llvmpipe', bool(llvm), llvm[0] if llvm else 'no swrast/gallium driver'))
    try:
        setup.players_source(config)
        if setup.players_ok(config):
            probe_ok, probe_detail = setup.player_compatibility(config)
            checks.append(('exact bot protocol', probe_ok, probe_detail))
    except SystemExit as e:
        checks.append(('bot dependency profile', False, str(e)))
    home = common.cache_home().resolve()
    checks.append(('cache on disk', not str(home).startswith(('/tmp', '/dev/shm')), str(home)))
    problem = common.cache_home_problem(home)
    checks.append(('cache is not a checkout', problem is None, problem or 'ok'))
    if problem is None:  # the check binds a socket where runs do
        checks.append(('local IPC', *uds.availability(common.runs_dir())))
    ok, missing = setup.ready_state(config)
    checks.append(('cache installed', ok, 'complete' if ok else 'missing ' + ', '.join(missing) + ' (run mc-ai-e2e setup)'))
    for name, good, detail in checks:
        print(f'{"ok  " if good else "FAIL"} {name}: {detail}')
        if not good and name != 'cache installed':
            problems.append(name)
    for i in range(max(1, int(config['limits']['slots']))):
        h = slots.holder(i)
        print(f'info slot {i}: ' + (f'held by {h[0]}/{h[1]}' if h else 'free'))
    print(f'info extra slot admission: {"admit" if slots.admission(config)[0] else "deny"} '
          f'({slots.admission(config)[1]})')
    if problems:
        print(f'doctor: {len(problems)} problem(s): {", ".join(problems)}')
        return 1
    return 0


CHEST = (2, -60, 0)
# Items of the selftest chest: a name, lore, enchantments and custom data, as parity needs them.
CHEST_ITEMS = ('[{Slot:0b,id:"minecraft:diamond_sword",count:1,components:{"minecraft:custom_name":'
               '{text:"Blade",color:"gold",italic:false},"minecraft:lore":["Line one",{text:"Two",bold:true}],'
               '"minecraft:enchantments":{"minecraft:sharpness":3},"minecraft:custom_data":{foo:1b,bar:"x"}}},'
               '{Slot:1b,id:"minecraft:diamond",count:5},'
               '{Slot:2b,id:"minecraft:paper",count:2,components:{"minecraft:item_name":{text:"Ticket",color:"aqua"},'
               '"minecraft:custom_data":{ticket:42}}},'
               '{Slot:3b,id:"minecraft:iron_pickaxe",count:1,components:{"minecraft:damage":10,'
               '"minecraft:enchantments":{"minecraft:efficiency":2,"minecraft:unbreaking":1}}},'
               '{Slot:4b,id:"minecraft:leather_chestplate",count:1,components:{"minecraft:dyed_color":16711680,'
               '"minecraft:trim":{material:"minecraft:gold",pattern:"minecraft:coast"},'
               '"minecraft:tooltip_display":{hidden_components:["minecraft:dyed_color"]}}},'
               '{Slot:5b,id:"minecraft:enchanted_book",count:1,components:{"minecraft:stored_enchantments":'
               '{"minecraft:mending":1}}}]')
GIVE = ('minecraft:stick[minecraft:custom_name={text:"Pointer",color:"red"},minecraft:lore=["L1"]] 3',
        'minecraft:golden_apple 2')


def selftest_run(a, names, client_mode, op=True):
    ns = argparse.Namespace(module=[], jar=[], overlay=[], evidence=a.evidence, name='selftest', player=names,
                            op=op, no_client=False, client=client_mode, keep=False, allow_plugin_errors=False,
                            record=False)
    return create_run(ns)


def poll(check, seconds, step=0.2):
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(step)


def selftest_console(state, command):
    from . import rcon
    return common.strip_colours(rcon.command(state['ports']['rcon'], state['rcon_password'], command)).strip()


def place_chest(state, names):
    """The selftest chest beside the players, who stand still next to it."""
    x, y, z = CHEST
    for i, name in enumerate(names):
        selftest_console(state, f'minecraft:tp {name} 0 {y} {i}')
    return selftest_console(state, f'minecraft:setblock {x} {y} {z} minecraft:chest{{Items:{CHEST_ITEMS}}}')


def sees_chat(driver, needle):
    return any(needle in (m.get('plain') or '') for m in driver.chat(50)['messages'])


def captured(argv):
    """(exit code, stdout) of one mc-ai-e2e subcommand run in this process."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = run_subcommand(argv)
    return code, out.getvalue()


def selftest_bots(a, run_dir, state, results):
    """Two bots: commands and each other's chat, one chest seen by both, restart, both back."""
    one, two = (drivers.for_player(state, p) for p in players.of(state))
    reply = selftest_console(state, 'minecraft:list')
    results['console list names both players'] = one.name in reply and two.name in reply
    print(f'selftest: console list -> {reply}')
    token = os.urandom(3).hex()
    started = time.monotonic()
    v = one.cmd(f'say ping-{token}', 1.5)
    print(f'selftest: {one.name} cmd say -> {v["lines"]} ({(time.monotonic() - started) * 1000:.0f} ms)')
    results[f'{two.name} sees the say of {one.name}'] = bool(poll(lambda: sees_chat(two, f'ping-{token}'), 5))
    two.cmd(f'me waves pong-{token}', 1.5)
    results[f'{one.name} sees the /me of {two.name}'] = bool(poll(lambda: sees_chat(one, f'pong-{token}'), 5))
    # log --mark sets the mark and prints one line; do runs several steps in one call
    code, out = captured(['log', state['run_id'], '--mark'])
    results['log --mark prints only "mark set"'] = (code, out) == (0, 'mark set\n')
    code, out = captured(['do', state['run_id'], '--as', one.name, 'chat --mark', f'cmd say do-{token}',
                          'chat --since-mark', 'console minecraft:list'])
    print('selftest: do ->\n  ' + out.rstrip().replace('\n', '\n  '))
    results['do runs four steps under their headers'] = (
        code == 0 and out.count('\n# ') == 3 and out.startswith('# chat --mark\nmark set\n')
        and out.count(f'do-{token}') >= 2 and two.name in out)
    print(f'selftest: chest -> {place_chest(state, [one.name, two.name])}')
    for d in (one, two):
        d.use_block(*CHEST)
    s1, s2 = one.screen(), two.screen()
    results['both players see the chest'] = all(s.get('open') and s.get('menuType') == 'minecraft:generic_9x3'
                                                for s in (s1, s2))
    v = one.click([client.click_spec(0, shift=True)])
    print(f'selftest: {one.name} shift-clicks slot 0 ->\n  ' +
          client.format_changes(v['before'], v['after']).replace('\n', '\n  '))
    gone = poll(lambda: not any(r['idx'] == 0 for r in two.screen()['slots']), 3)
    results[f'{two.name} sees slot 0 emptied'] = bool(gone)
    inv = one.inv()
    results[f'{one.name} holds the sword'] = any(r['item']['id'] == 'minecraft:diamond_sword' for r in inv['items'])
    for d in (one, two):
        d.close()
    r = control(run_dir, state, {'op': 'restart'})
    results['restart'] = bool(r.get('ok'))
    print(f'selftest: restart -> {json.dumps(r.get("timings"))}')
    state = run_state(run_dir)
    listed = {p['name']: p['online'] for p in players.call(state, [{'op': 'list'}], timeout=15)[0]}
    results['both players back after restart'] = listed.get(one.name) is True and listed.get(two.name) is True
    v = one.cmd(f'say back-{token}', 1.5)
    results[f'{one.name} answers after restart'] = any(f'back-{token}' in client.strip(l) for l in v['lines'])
    latency = {}
    for name, fn in (('screen', lambda: one.screen()), ('hud', lambda: one.hud()),
                     ('cmd', lambda: one.cmd('help', 1.5))):
        times = []
        for _ in range(5):
            t = time.monotonic()
            fn()
            times.append((time.monotonic() - t) * 1000)
        latency[name] = round(sorted(times)[2])
    print(f'selftest: median ms per driver call (no CLI start-up): {latency}')
    from . import setup
    camera_ok, detail = setup.camera_compatibility(common.read_json(Path(run_dir) / 'config.json'))
    if not camera_ok:
        print(f'selftest: SKIP shot --do through the camera: {detail}')
        return
    # One picture through the camera: the bot is handed over, the step opens the chest on the
    # real client, the picture is taken, and the bot takes the player back.
    started = time.monotonic()
    code = run_subcommand(['shot', state['run_id'], 'selftest-shot', '--as', one.name,
                           '--do', f'run look x={CHEST[0]} y={CHEST[1]} z={CHEST[2]} use=true',
                           '--do', 'expect --screen . --timeout 5'])
    shot = Path(state['evidence_dir']) / 'selftest-shot.jpg'
    results['shot --do through the camera'] = code == 0 and shot.is_file() and shot.stat().st_size > 1000
    print(f'selftest: shot --do -> exit {code}, {shot} ({time.monotonic() - started:.1f} s)')
    state = run_state(run_dir)
    listed = {p['name']: p['online'] for p in players.call(state, [{'op': 'list'}], timeout=15)[0]}
    results[f'{one.name} back on its bot after the shot'] = (
        listed.get(one.name) is True and players.find(state, one.name)['driver'] == 'bot')


def selftest_client(a, run_dir, state, results):
    """The real-client path: console, chat through the client, screenshot, recording, restart."""
    token = f'selftest-{os.urandom(3).hex()}'
    reply = selftest_console(state, 'minecraft:list')
    results['console list'] = 'players online' in reply and state['player'] in reply
    print(f'selftest: console list -> {reply}')
    code, out, tools, wall = call_mcp(state, [('mc_run_command', {'command': f'say {token}'})],
                                      run_dir / 'tmp' / 'mcp-out')
    report_overhead(tools, wall)
    results['say via client seen in chat'] = bool(poll(lambda: token in call_mcp(
        state, [('mc_chat_history', {'limit': 20})], run_dir / 'tmp' / 'mcp-out')[1], 10, 1))
    shot, _, _ = take_shot(run_dir, state, 'selftest', 1, 0.85)
    results['screenshot'] = shot.is_file() and shot.stat().st_size > 1000
    print(f'selftest: screenshot {shot}')
    r = control(run_dir, state, {'op': 'record-start', 'name': 'selftest-clip', 'fps': 10, 'max_seconds': 30})
    if r.get('ok'):
        time.sleep(2)
        r = control(run_dir, state, {'op': 'record-stop'})
    results['record 2 s'] = bool(r.get('ok')) and r.get('size_bytes', 0) > 1000 and (r.get('duration_s') or 0) >= 1.5
    print(f'selftest: record -> {r.get("path")} {r.get("duration_s")} s {r.get("size_bytes")} bytes')
    r = control(run_dir, state, {'op': 'packets-start', 'name': 'selftest', 'only': []})
    if r.get('ok'):
        call_mcp(state, [('mc_run_command', {'command': f'say {token}-packets'})], run_dir / 'tmp' / 'mcp-out')
        time.sleep(2)
        r = control(run_dir, state, {'op': 'packets-stop'})
    results['packet capture (C2S and S2C)'] = bool(r.get('ok')) and r.get('s2c', 0) > 0 and r.get('c2s', 0) > 0
    print(f'selftest: packets -> {capture.format_summary(r) if r.get("ok") else r.get("error")}')
    results['resource reload with a pack'] = selftest_reload(run_dir, state)
    r = control(run_dir, state, {'op': 'restart'})
    results['restart with rejoin'] = bool(r.get('ok'))
    print(f'selftest: restart -> {json.dumps(r.get("timings"))} {r.get("jars")}')
    code, out, _, _ = call_mcp(state, [('mc_snapshot', {})], run_dir / 'tmp' / 'mcp-out')
    results['client in world after restart'] = code == 0 and f'"name": "{state["player"]}"' in out


def selftest_reload(run_dir, state):
    """reload --pack with a pack of the client's own format: it loads and stays selected."""
    real = drivers.for_player(state, players.find(state, state['player']))
    try:
        _, v = real.run_recipe('reload', {'timeoutMs': 120000}, timeout_ms=125000)
        print(f'selftest: reload -> {v["ms"]} ms, pack format {v["packFormat"]}')
        fmt = v['packFormat']
        pack = Path(run_dir) / 'tmp' / 'selftest-pack'
        pack.mkdir(parents=True, exist_ok=True)
        (pack / 'pack.mcmeta').write_text(json.dumps({'pack': {
            'description': 'mc-ai-e2e selftest', 'pack_format': fmt, 'min_format': fmt, 'max_format': fmt}}))
        pack_id = capture.install_pack(state['run_id'], pack, camera.packs_dir())
        _, v = real.run_recipe('reload', {'pack': pack_id, 'timeoutMs': 120000}, timeout_ms=125000)
    except (drivers.ClientError, ValueError, OSError) as e:
        print(f'selftest: reload -> {e}')
        return False
    print(f'selftest: reload --pack -> {v["ms"]} ms, packs {capture.pack_summary(v["selected"])}')
    return bool(v.get('packActive'))


def json_diff(a, b, path=''):
    """Paths where two JSON values differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += json_diff(a.get(k, '<absent>'), b.get(k, '<absent>'), f'{path}.{k}')
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in json_diff(x, y, f'{path}[{i}]')]
    return [] if a == b else [f'{path}: client={json.dumps(a, ensure_ascii=False)[:160]} '
                              f'bot={json.dumps(b, ensure_ascii=False)[:160]}']


def selftest_parity(a, run_dir, state, results):
    """The same chest, inventory and items through the real client and through a bot: the
    --json output of screen, inv and item must be identical after normalisation."""
    real, bot = (drivers.for_player(state, p) for p in players.of(state))
    print(f'selftest: chest -> {place_chest(state, [real.name, bot.name])}')
    for d in (real, bot):
        for item in GIVE:
            selftest_console(state, f'minecraft:give {d.name} {item}')
    time.sleep(1)
    for d in (real, bot):
        d.use_block(*CHEST)
    checks = [('screen --json', lambda d: d.screen(False, True)), ('screen --json --all', lambda d: d.screen(True, True)),
              ('inv --json', lambda d: d.inv(True))]
    checks += [(f'item slot {i} --json', lambda d, i=i: d.item('slot', i)) for i in range(6)]
    checks += [('item cursor --json', lambda d: d.item('cursor', None))]
    for name, fn in checks:
        diffs = json_diff(fn(real), fn(bot))
        results[f'parity {name}'] = not diffs
        for line in diffs[:12]:
            print(f'  {name} {line}')
    for d in (real, bot):
        d.close()
    for name, fn in (('inv --json after close', lambda d: d.inv(True)),
                     ('item slot 0 (inventory) --json', lambda d: d.item('slot', 0)),
                     ('hotbar 1', lambda d: d.hotbar(0))):
        diffs = json_diff(fn(real), fn(bot))
        results[f'parity {name}'] = not diffs
        for line in diffs[:12]:
            print(f'  {name} {line}')


def cmd_selftest(a):
    t0 = time.time()
    mode = 'parity' if a.parity else 'client' if a.client else 'bots'
    names = {'bots': ['e2e_tester', 'e2e_second'], 'client': ['e2e_tester'],
             'parity': ['e2e_tester', 'e2e_bot']}[mode]
    run_dir = selftest_run(a, names, client_mode=mode != 'bots')
    print(f'selftest ({mode}): run {run_dir.name}', flush=True)
    results, failed = {}, False
    try:
        code, state = wait_run(run_dir, a.wait_seconds, quiet=False)
        if code:
            raise SystemExit(f'selftest: run did not become ready (exit {code})')
        {'bots': selftest_bots, 'client': selftest_client, 'parity': selftest_parity}[mode](a, run_dir, state, results)
    except (SystemExit, drivers.ClientError, players.PlayerError) as e:
        print(f'selftest: {e}')
        failed = True
    finally:
        final = stop_run(run_dir)
    failed = failed or not results or not all(results.values())
    print(f'selftest ({mode}) summary:')
    for k, v in results.items():
        print(f'  {"PASS" if v else "FAIL"} {k}')
    print(f'  phases (s): {json.dumps(phase_seconds(final.get("timings", {})))}')
    print(f'  memory at ready: {final.get("memory_at_ready")}')
    print(f"  peak memory of the run unit: {final.get('memory_peak_mb')} MB, of the server: "
          f"{final.get('server_memory_peak_mb')} MB")
    print(f'  total wall: {time.time() - t0:.0f} s; evidence {final.get("evidence_dir")}')
    print(f'selftest: {"FAIL" if failed else "PASS"}')
    return 1 if failed else 0


def guide_sections(text):
    """docs/guide.md -> [(name, text)]: the part before the first '## ' heading is 'intro', each
    '## Heading' section is named by its heading in lower case with words joined by '-'."""
    sections, name, lines = [], 'intro', []
    for line in text.splitlines(keepends=True):
        if line.startswith('## '):
            sections.append((name, ''.join(lines)))
            name, lines = re.sub(r'[^a-z0-9]+', '-', line[3:].lower()).strip('-'), []
        lines.append(line)
    sections.append((name, ''.join(lines)))
    return [(n, t) for n, t in sections if t.strip()]


def cmd_guide(a):
    text = common.GUIDE.read_text()
    sections = guide_sections(text)
    if a.list:
        for name, body in sections:
            title = body.splitlines()[0].removeprefix('## ').removeprefix('# ')
            print(f'{name}: {title}')
        return 0
    if a.section:
        for name, body in sections:
            if name == a.section:
                sys.stdout.write(body)
                return 0
        die(f'no guide section {a.section!r}; mc-ai-e2e guide --list names them', 2)
    sys.stdout.write(text)
    return 0


def cmd_supervise(a):
    from . import supervisor
    return supervisor.main(a.run_dir)


def parser():
    p = argparse.ArgumentParser(prog='mc-ai-e2e', description='Local headless Paper + client test runs.')
    p.add_argument('--version', action='version', version=f'mc-ai-e2e {common.version()}')
    p.add_argument('--project', metavar='DIR',
                   help='project under test (default: $MC_AI_E2E_PROJECT, else the git top level of the '
                        'current directory)')
    sub = p.add_subparsers(dest='cmd', required=True)
    gd = sub.add_parser('guide', help='print the agent guide (docs/guide.md), or one --section of it')
    gd.add_argument('--section', metavar='NAME')
    gd.add_argument('--list', action='store_true', help='name the sections')
    gd.set_defaults(fn=cmd_guide)
    se = sub.add_parser('setup', help='install tools, Paper, client and the server template')
    se.add_argument('--refresh', action='store_true',
                    help='re-resolve paper.build through the PaperMC API and rebuild the template')
    se.set_defaults(fn=cmd_setup)
    sub.add_parser('doctor', help='check host prerequisites and cache state').set_defaults(fn=cmd_doctor)
    up = sub.add_parser('up', help='start a run and wait until it is ready')
    up.add_argument('--module', action='append',
                    help="Gradle path whose <project>/e2e/env/modules/<key>.toml manifest to use (repeatable)")
    up.add_argument('--jar', action='append', help='plugin jar to install (repeatable)')
    up.add_argument('--overlay', action='append', help='directory copied over the server root (repeatable)')
    up.add_argument('--evidence', help='evidence dir (default <project>/build/e2e/runs/<run>)')
    up.add_argument('--name', help='label for the run')
    up.add_argument('--player', action='append', metavar='NAME',
                    help='offline player name (repeatable; default e2e_tester); every player is a bot '
                         'unless --client')
    up.add_argument('--op', action='store_true', help='op the first player once joined')
    up.add_argument('--client', action='store_true',
                    help='give the first player the camera (the real client) from start to down; blocks '
                         "other runs' pictures meanwhile")
    up.add_argument('--no-client', action='store_true', help='server only, no players')
    up.add_argument('--keep', action='store_true', help='keep the run dir after teardown')
    up.add_argument('--allow-plugin-errors', action='store_true')
    up.add_argument('--record', action='store_true', help='with --client: record the camera (5 fps) to session.mp4')
    up.add_argument('--wait-seconds', type=int, default=540)
    up.set_defaults(fn=cmd_up)
    w = sub.add_parser('wait', help='resume waiting for a run')
    w.add_argument('run')
    w.add_argument('--wait-seconds', type=int, default=540)
    w.set_defaults(fn=cmd_wait)
    st = sub.add_parser('status', help='slots and runs')
    st.add_argument('run', nargs='?')
    st.add_argument('--json', action='store_true')
    st.set_defaults(fn=cmd_status)
    c = sub.add_parser('console', help='run a server console command; print the reply (exit 1 on an error reply)',
                       usage='mc-ai-e2e console <run> [--wait S] [--rcon|--log] <command...>',
                       description='Bare runs use RCON. Runs with plugins write to the console FIFO and '
                                   'read the reply from the server log, because plugin commands answer '
                                   'after RCON has replied.')
    c.add_argument('run')
    c.add_argument('--wait', type=float, default=2.0, help='seconds to wait for a log reply (default 2)')
    c.add_argument('command', nargs=argparse.REMAINDER)
    c.set_defaults(fn=cmd_console)
    lg = sub.add_parser('log', help='read the server or client latest.log')
    lg.add_argument('run')
    lg.add_argument('--client', action='store_true')
    lg.add_argument('--tail', type=int)
    lg.add_argument('--grep')
    lg.add_argument('--since-mark', action='store_true')
    lg.add_argument('--mark', action='store_true')
    lg.set_defaults(fn=cmd_log)
    mc = sub.add_parser('mc', help="call mcdev-mcp tools: <tool> ['<json>'] ... | --list")
    mc.add_argument('run')
    mc.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    mc.add_argument('tools', nargs=argparse.REMAINDER)
    mc.set_defaults(fn=cmd_mc)
    cm = sub.add_parser('cmd', help='run a slash command as the player; print the chat it caused',
                        usage='mc-ai-e2e cmd <run> [--op] [--as NAME] <command...> [--wait S] [--wait-screen [S]] '
                              '[--expect REGEX [--timeout S]] [--json]',
                        description='--op (before the command) ops the player for this one command '
                                    'and deops it afterwards; an already-opped player stays opped. '
                                    '--wait-screen waits up to S seconds (default 5) for a menu to open. '
                                    '--expect waits up to --timeout S seconds (default 10) for a chat line, '
                                    'action bar or title matching REGEX, prints it, and exits 1 with what '
                                    'arrived when none matches.')
    cm.add_argument('run')
    cm.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    cm.add_argument('command', nargs=argparse.REMAINDER)
    cm.add_argument('--wait', type=float, default=1.5, help='seconds to wait for chat (default 1.5)')
    cm.add_argument('--json', action='store_true')
    cm.set_defaults(fn=cmd_cmd)
    sy = sub.add_parser('say', help="type plain chat (not a command) as the player; print what it caused",
                        usage='mc-ai-e2e say <run> [--as NAME] <text...> [--wait S] [--json]')
    sy.add_argument('run')
    sy.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    sy.add_argument('text', nargs=argparse.REMAINDER)
    sy.add_argument('--wait', type=float, default=1.5, help='seconds to wait for chat (default 1.5)')
    sy.add_argument('--json', action='store_true')
    sy.set_defaults(fn=cmd_say)
    ex = sub.add_parser('expect', help='wait for a chat line, screen, action bar, title, inventory item, '
                                       'menu item or position; print the match',
                        usage='mc-ai-e2e expect <run> [--as NAME] (--chat RX | --screen RX | --no-screen | '
                              '--actionbar RX | --title RX | --inv ID [--count N] | --near X [Y] Z '
                              '[--tolerance B] | [--item ID] [--name RX] [--lore RX] [--screen RX]) [--timeout S]',
                        description='Exit 1 on timeout, naming what was awaited and what was seen last; '
                                    'exit 2 for a bad flag, id or regex. --chat matches lines received '
                                    "since the player's last cmd/say (else since expect started). "
                                    '--item/--name/--lore select one stack of the open menu (not your '
                                    'own inventory), all on the same stack; --screen with them also '
                                    'requires the title.')
    ex.add_argument('run')
    ex.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    ex.add_argument('--chat', metavar='REGEX')
    ex.add_argument('--screen', metavar='REGEX', help='an open menu whose title matches')
    ex.add_argument('--no-screen', action='store_true', help='no menu open')
    ex.add_argument('--actionbar', metavar='REGEX')
    ex.add_argument('--title', metavar='REGEX', help='title or subtitle')
    ex.add_argument('--inv', metavar='ID', help='an item in the inventory (0-35 and offhand; '
                                                'diamond means minecraft:diamond)')
    ex.add_argument('--count', type=int, metavar='N', help='--inv: at least N across all its stacks (default 1)')
    ex.add_argument('--near', type=conditions.coordinate, nargs='+', metavar='C',
                    help='the player within --tolerance of X Y Z, or X Z, on every axis')
    ex.add_argument('--tolerance', type=conditions.tolerance, metavar='B', help='--near: blocks (default 1)')
    ex.add_argument('--item', metavar='ID', help='a menu item with this id')
    ex.add_argument('--name', metavar='REGEX', help="a menu item whose name matches")
    ex.add_argument('--lore', metavar='REGEX', help='a menu item with a matching lore line')
    ex.add_argument('--timeout', type=conditions.seconds, default=conditions.DEFAULT_TIMEOUT,
                    help='seconds (default 5)')
    ex.set_defaults(fn=cmd_expect)
    pl = sub.add_parser('player', help='players of a run: add <name> [--op] | remove <name> | list [--json]')
    pl.add_argument('run')
    pl.add_argument('action', choices=('add', 'remove', 'list'))
    pl.add_argument('name', nargs='?')
    pl.add_argument('--op', action='store_true', help='add: op the new player')
    pl.add_argument('--json', action='store_true')
    pl.set_defaults(fn=cmd_player)
    ch = sub.add_parser('chat', help='recent chat of the player, plain text')
    ch.add_argument('run')
    ch.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    ch.add_argument('--limit', type=int, default=20)
    ch.add_argument('--json', action='store_true', help='component form (colours, click/hover events)')
    ch.add_argument('--mark', action='store_true')
    ch.add_argument('--since-mark', action='store_true')
    ch.set_defaults(fn=cmd_chat)
    sc = sub.add_parser('screen', help='the open screen: title, slots with name and lore, cursor, widgets')
    sc.add_argument('run')
    sc.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    sc.add_argument('--json', action='store_true')
    sc.add_argument('--all', action='store_true',
                    help='one line per slot, empty slots too (default: identical items share a line)')
    sc.set_defaults(fn=cmd_screen)
    ck = sub.add_parser('click', help='click a slot of the open container; print what changed',
                        usage='mc-ai-e2e click <run> <slot> [--right|--middle|--shift|--double|--drop|'
                              '--drop-stack|--offhand|--hotbar N] [--json]\n'
                              '       mc-ai-e2e click <run> [--item ID] [--name RX] [--lore RX] [--screen RX] '
                              '[--timeout S] [mode flags] [--json]\n'
                              '       mc-ai-e2e click <run> --outside [--right] [--json]',
                        description='Slots are the open menu\'s indices as `mc-ai-e2e screen` lists them. '
                                    '--offhand swaps the slot with the offhand (the offhand has no '
                                    'slot index in a container menu); --outside clicks outside the '
                                    'window and takes no slot. --item/--name/--lore click by item instead: '
                                    'wait (--timeout, 5 s) until exactly one stack of the menu part (never '
                                    'your own inventory) matches all of them, then click it once; several '
                                    'matches or a timeout click nothing and exit 1. --screen also requires '
                                    'the menu title.')
    ck.add_argument('run')
    ck.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    ck.add_argument('slot', nargs='?', help='a slot index, or hotbar:1-9, inv:0-26 (resolved against the open menu)')
    for flag in ('--right', '--middle', '--shift', '--double', '--drop', '--drop-stack', '--offhand',
                 '--outside', '--json'):
        ck.add_argument(flag, action='store_true')
    ck.add_argument('--hotbar', type=int, metavar='N', help='number-key swap with hotbar 1-9')
    ck.add_argument('--item', metavar='ID', help='click the menu item with this id (diamond = minecraft:diamond)')
    ck.add_argument('--name', metavar='REGEX', help='... whose name matches')
    ck.add_argument('--lore', metavar='REGEX', help='... with a matching lore line')
    ck.add_argument('--screen', metavar='REGEX', help='... in a menu whose title matches')
    ck.add_argument('--timeout', type=conditions.seconds, metavar='S', help='seconds to wait for it (default 5)')
    ck.set_defaults(fn=cmd_click)
    dr = sub.add_parser('drag', help='drag the cursor stack across slots: <slot,slot,...>')
    dr.add_argument('run')
    dr.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    dr.add_argument('slots', help='slot indices or aliases (hotbar:N, inv:N), comma-separated')
    dr.add_argument('--right', action='store_true', help='one item per slot')
    dr.add_argument('--json', action='store_true')
    dr.set_defaults(fn=cmd_drag)
    cl = sub.add_parser('close', help='close the open screen as Escape does')
    cl.add_argument('run')
    cl.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    cl.set_defaults(fn=cmd_close)
    iv = sub.add_parser('inv', help='player inventory, armour, offhand and held item')
    iv.add_argument('run')
    iv.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    iv.add_argument('--json', action='store_true')
    iv.set_defaults(fn=cmd_inv)
    rj = sub.add_parser('rejoin', help="leave the server and join the run's own server again; print the time")
    rj.add_argument('run')
    rj.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    rj.add_argument('--timeout', type=int, default=40, help='seconds for the join and for the world (default 40)')
    rj.set_defaults(fn=cmd_rejoin)
    it = sub.add_parser('item', help='one item: id, count, name, lore and data components (key = value)',
                        usage='mc-ai-e2e item <run> {cursor|held|offhand|slot N|hotbar:N|inv:N} [--component ID]... [--defaults] [--json]',
                        description='slot N is a slot of the open menu, or of the player inventory '
                                    '(0-35, 36-39 armour, 40 offhand) when no menu is open; hotbar:1-9 and '
                                    'inv:0-26 name the player inventory in either case. Components '
                                    'are the ones set on the stack; --defaults adds the item type\'s own.')
    it.add_argument('run')
    it.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    it.add_argument('where', nargs='+')
    it.add_argument('--component', action='append', metavar='ID',
                    help='print only this component (repeatable), or "absent"; an absent component exits 0, '
                         'a slot without an item exits 1')
    it.add_argument('--defaults', action='store_true')
    it.add_argument('--json', action='store_true')
    it.set_defaults(fn=cmd_item)
    hd = sub.add_parser('hud', help='action bar, title, boss bars, sidebar, tab list, player status')
    hd.add_argument('run')
    hd.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    hd.add_argument('--json', action='store_true')
    hd.set_defaults(fn=cmd_hud)
    hb = sub.add_parser('hotbar', help='select hotbar slot 1-9')
    hb.add_argument('run')
    hb.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    hb.add_argument('slot', type=int)
    hb.set_defaults(fn=cmd_hotbar)
    ru = sub.add_parser('run', help="run a Groovy script (the tool's lib/groovy/<name>.groovy or a path) with key=value params")
    ru.add_argument('run')
    ru.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    ru.add_argument('script')
    ru.add_argument('params', nargs='*')
    ru.add_argument('--timeout-ms', type=int, help='mc_execute deadline (default 10000)')
    ru.add_argument('--json', action='store_true', help='a bot: the full result as JSON instead of one line')
    ru.set_defaults(fn=cmd_run)
    lk = sub.add_parser('look', help='what the player looks at: block or entity, distance, yaw and pitch')
    lk.add_argument('run')
    lk.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    lk.add_argument('--json', action='store_true')
    lk.set_defaults(fn=cmd_look)
    en = sub.add_parser('entities', help='entities near the player: id, type, name, position, health, held items')
    en.add_argument('run')
    en.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    en.add_argument('--range', type=float, default=16.0, help='blocks (default 16)')
    en.add_argument('--type', metavar='ID', help='only this entity type (pig or minecraft:pig)')
    en.add_argument('--json', action='store_true')
    en.set_defaults(fn=cmd_entities)
    bl = sub.add_parser('block', help='the block state at x y z and, for a sign, its text')
    bl.add_argument('run')
    bl.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    bl.add_argument('x', type=int)
    bl.add_argument('y', type=int)
    bl.add_argument('z', type=int)
    bl.add_argument('--json', action='store_true')
    bl.set_defaults(fn=cmd_block)
    do = sub.add_parser('do', help="several steps in one call: each a player subcommand without run and --as, "
                                   "or 'console <command>' / 'log ...'; stops at the first failing step",
                        usage="mc-ai-e2e do <run> [--as NAME] [--report NAME] '<step>' '<step>' ...",
                        description="Runs the steps in order through the player's current driver (bot or "
                                    "camera), printing each step's output under a '# <step>' line, and stops "
                                    "at the first failing step with its exit code. A step is what follows "
                                    "the run in a player command ('cmd sv --wait-screen', 'click hotbar:1', "
                                    "'screen'), or 'console <command>' and 'log --mark' for the run. "
                                    "--report NAME also writes NAME.junit.xml and NAME.report.json (each "
                                    "step's status, exit code and time; later steps skipped) into the run's "
                                    "evidence dir; the text of cmd, say, console, run and mc steps is left out.")
    do.add_argument('run')
    do.add_argument('--as', dest='as_', metavar='NAME', help='the player of every step (default: the first)')
    do.add_argument('--report', metavar='NAME', help='write NAME.junit.xml and NAME.report.json into the evidence dir')
    do.add_argument('steps', nargs='+', metavar='STEP')
    do.set_defaults(fn=cmd_do)
    sh = sub.add_parser('shot', help="screenshot through the camera into the evidence dir; a bot player is "
                                     "handed to the camera for the picture and back",
                        usage="mc-ai-e2e shot <run> <name> [--as NAME] [--do '<player subcommand>']... [--hover SLOT] "
                              "[--downscale N] [--quality Q]",
                        description="For a bot player, shot takes the camera lease, runs each --do step on the "
                                    "real client in order (e.g. --do 'cmd sv --wait-screen 6' --do 'click 12'; a "
                                    "failing step aborts), hovers --hover SLOT so its tooltip shows, takes the "
                                    "picture and hands the player back to its bot. The steps really happen on "
                                    "the server (a command runs again): use them to navigate to what the "
                                    "picture shows, never for actions with side effects. For a player that "
                                    "already has the camera (camera on) the steps run and the picture is taken "
                                    "with no handover.")
    sh.add_argument('run')
    sh.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    sh.add_argument('name')
    sh.add_argument('--do', action='append', metavar='STEP', help='a player subcommand without run and --as, repeatable')
    sh.add_argument('--hover', type=int, metavar='SLOT', help='hover this slot of the open menu first')
    sh.add_argument('--downscale', type=int, default=1)
    sh.add_argument('--quality', type=float, default=0.85)
    sh.add_argument('--wait-seconds', type=int, help='seconds to wait for the camera lease (camera.lease_wait_seconds)')
    sh.set_defaults(fn=cmd_shot)
    ca = sub.add_parser('camera', help="the host's shared real client: <run> on [--as NAME] | <run> off | status | stop",
                        usage='mc-ai-e2e camera <run> on [--as NAME] [--wait-seconds S]\n'
                              '       mc-ai-e2e camera <run> off\n       mc-ai-e2e camera status [--json] | stop [--force]',
                        description="on: wait for the host-wide camera lease (exit 75 after --wait-seconds, run it "
                                    "again to resume), disconnect the player's bot and join this run's server from "
                                    "the real client under the player's name; client-only commands (shot, record, "
                                    "mc, run, hover, item --defaults) then work for that player. off: the bot "
                                    "takes the player back. The lease ends by itself with the run and after "
                                    "camera.lease_idle_seconds without a client command. Other runs wait while "
                                    "you hold it: keep leases short.")
    ca.add_argument('target', metavar='run|status|stop')
    ca.add_argument('action', nargs='?', choices=('on', 'off'))
    ca.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    ca.add_argument('--wait-seconds', type=int, help='seconds to wait for the lease (camera.lease_wait_seconds)')
    ca.add_argument('--json', action='store_true')
    ca.add_argument('--force', action='store_true', help='stop: even while leased')
    ca.set_defaults(fn=cmd_camera)
    hv = sub.add_parser('hover', help='camera: move the pointer over a slot of the open menu (its tooltip shows)')
    hv.add_argument('run')
    hv.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    hv.add_argument('slot', help='a slot index, or hotbar:1-9, inv:0-26')
    hv.set_defaults(fn=cmd_hover)
    rc = sub.add_parser('record', help='record the camera display: start <name> | stop (needs camera on)')
    rc.add_argument('run')
    rc.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    rc.add_argument('action', choices=('start', 'stop'))
    rc.add_argument('name', nargs='?')
    rc.add_argument('--fps', type=int, default=10)
    rc.add_argument('--max-seconds', type=int, default=300)
    rc.set_defaults(fn=cmd_record)
    pk = sub.add_parser('packets', help="capture the camera client's packets: start <name> [--only NAME]... | stop "
                                        '(needs camera on)',
                        description='start: Fabric Packet Logger writes every packet the camera client sends (C2S) '
                                    'and receives (S2C), with its data, until stop or the end of the lease; stop '
                                    'writes <evidence>/<name>.packets.log and prints the counts.')
    pk.add_argument('run')
    pk.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    pk.add_argument('action', choices=('start', 'stop'))
    pk.add_argument('name', nargs='?')
    pk.add_argument('--only', action='append', metavar='NAME',
                    help='keep only packets whose Mojang class name contains NAME (repeatable or comma-separated)')
    pk.set_defaults(fn=cmd_packets)
    rl = sub.add_parser('reload', help='camera: reload resource packs and shaders as F3+T does [--pack PATH] (needs camera on)',
                        description="Reload the camera client's resource packs (core shaders, post effects, "
                                    'textures). --pack copies a pack (directory or zip) into the client and selects '
                                    'it on top first; run it again after each change. The pack is removed when the '
                                    'lease ends. Exit 1 when the pack fails to load (the client then drops its packs).')
    rl.add_argument('run')
    rl.add_argument('--as', dest='as_', metavar='NAME', help='the player (default: the first)')
    rl.add_argument('--pack', metavar='PATH', help='a resource pack directory or zip to load on top')
    rl.add_argument('--timeout', type=float, default=120, help='seconds to wait for the reload (120)')
    rl.add_argument('--json', action='store_true')
    rl.set_defaults(fn=cmd_reload)
    rs = sub.add_parser('restart', help='restart the server with re-copied jars; the client rejoins')
    rs.add_argument('run')
    rs.set_defaults(fn=cmd_restart)
    d = sub.add_parser('down', help='stop a run (or --all) and wait for teardown')
    d.add_argument('run', nargs='?')
    d.add_argument('--all', action='store_true')
    d.add_argument('--keep', action='store_true')
    d.set_defaults(fn=cmd_down)
    sub.add_parser('gc', help='remove run dirs whose unit is gone').set_defaults(fn=cmd_gc)
    t = sub.add_parser('selftest', help='a bots-only run with two players and one shot --do through the camera '
                                        '(default), --client the real-client path, --parity bot and client '
                                        'output for the same chest')
    t.add_argument('--client', action='store_true')
    t.add_argument('--parity', action='store_true')
    t.add_argument('--evidence')
    t.add_argument('--wait-seconds', type=int, default=540)
    t.set_defaults(fn=cmd_selftest)
    cs = sub.add_parser('_camera')
    cs.set_defaults(fn=lambda a: __import__('mc_ai_e2e.camera', fromlist=['main']).main())
    sv = sub.add_parser('_supervise')
    sv.add_argument('run_dir')
    sv.set_defaults(fn=cmd_supervise)
    return p


# The outermost command's arguments (a shot's --do steps run through main again), for resume hints.
invoked_args = None


def main(argv=None):
    global invoked_args
    if invoked_args is None:
        invoked_args = list(sys.argv[1:] if argv is None else argv)
    a = parser().parse_args(argv)
    common.project_option = a.project
    if a.cmd == 'console' and not a.command:
        die('console needs a command', 2)
    return a.fn(a)
