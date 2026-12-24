"""Idempotent cache installation: tools, Paper, client, and the warm server template."""
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tarfile
import time
import tomllib
import urllib.parse
import urllib.request

from . import common, render

USER_AGENT = 'mc-ai-e2e/0.1 (local test harness)'


def say(message):
    print(f'setup: {message}', flush=True)


def fetch(url, dest, sha=None, seed=None):
    """Put url's content at dest; copy seed instead when its sha256 matches. Verifies sha."""
    dest = Path(dest)
    if dest.is_file() and (not sha or common.sha256(dest) == sha):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    seed = common.expand(seed) if seed else None
    if seed and seed.is_file() and sha and common.sha256(seed) == sha:
        say(f'copying {dest.name} from {seed}')
        shutil.copyfile(seed, part)
    else:
        say(f'downloading {url}')
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(request, timeout=120) as response, open(part, 'wb') as out:
            shutil.copyfileobj(response, out, 1 << 20)
    actual = common.sha256(part)
    if sha and actual != sha:
        part.unlink()
        raise SystemExit(f'setup: sha256 mismatch for {url}: expected {sha}, got {actual}')
    os.replace(part, dest)
    return dest


def extract_member(archive, suffix, dest):
    """Extract the single archive member whose name ends with suffix to dest (mode 0755)."""
    with tarfile.open(archive) as tar:
        member = next((m for m in tar.getmembers() if m.isfile() and m.name.endswith(suffix)), None)
        if member is None:
            raise SystemExit(f'setup: {suffix} not found in {archive}')
        part = Path(str(dest) + '.part')
        part.parent.mkdir(parents=True, exist_ok=True)
        with tar.extractfile(member) as src, open(part, 'wb') as out:
            shutil.copyfileobj(src, out, 1 << 20)
    part.chmod(0o755)
    os.replace(part, dest)


def install_binary(config, name, suffix):
    tool = config['tools'][name]
    dest = common.cache_home() / 'bin' / name
    stamp = dest.with_name(f'.{name}.sha256')
    if dest.is_file() and stamp.is_file() and stamp.read_text().strip() == tool['sha256']:
        return dest
    archive = fetch(tool['url'], common.cache_home() / 'dl' / tool['url'].rsplit('/', 1)[1],
                    tool.get('sha256'), tool.get('seed'))
    extract_member(archive, suffix, dest)
    stamp.write_text(tool['sha256'] + '\n')
    archive.unlink()
    return dest


# The camera's mods, each a [tools.<name>] download: DebugBridge drives the client, Packet Logger
# captures its packets (`packets`) and needs Fabric API.
CAMERA_MODS = ('debugbridge', 'fabric_api', 'packet_logger')


def mod_jar(config, name):
    tool = config['tools'][name]
    return common.cache_home() / 'mods' / urllib.parse.unquote(tool['url'].rsplit('/', 1)[1])


def debugbridge_jar(config):
    return mod_jar(config, 'debugbridge')


def camera_mod_jars(config):
    return [mod_jar(config, name) for name in CAMERA_MODS]


def mcdev_dir():
    return common.cache_home() / 'mcdev'


def _package_version(root, package):
    data = common.read_json(Path(root) / 'node_modules' / package / 'package.json', {})
    return data.get('version')


def mcdev_ok(config, root=None):
    tool = config['tools']['mcdev']
    root = root or mcdev_dir()
    return (_package_version(root, 'mcdev-mcp') == tool['version'] and
            _package_version(root, '@modelcontextprotocol/sdk') == tool['sdk_version'])


def install_mcdev(config):
    if mcdev_ok(config):
        return
    tool, dest = config['tools']['mcdev'], mcdev_dir()
    seed = common.expand(tool['seed']) if tool.get('seed') else None
    shutil.rmtree(dest, ignore_errors=True)
    if tool.get('seed') and mcdev_ok(config, seed):
        say(f'copying mcdev-mcp {tool["version"]} from {seed}')
        shutil.copytree(seed, dest, symlinks=True)
        return
    dest.mkdir(parents=True)
    npm = ['npm', 'install', '--no-audit', '--no-fund', '--prefix', str(dest),
           f'mcdev-mcp@{tool["version"]}', f'@modelcontextprotocol/sdk@{tool["sdk_version"]}']
    if shutil.which('t3-build'):
        npm = ['t3-build', *npm]
    say(f'installing {" ".join(npm[-2:])}')
    subprocess.run(npm, check=True)
    if not mcdev_ok(config):
        raise SystemExit('setup: mcdev-mcp install did not produce the pinned versions')


PLAYERS_SRC = common.LIB_DIR / 'players'


def players_source(config=None):
    """Either the shipped published lock or an explicitly reviewed project-local profile."""
    custom = (config or {}).get('players', {}).get('dependency_dir')
    source = Path(custom) if custom else PLAYERS_SRC
    for name in ('package.json', 'package-lock.json'):
        if not (source / name).is_file():
            raise SystemExit(f'setup: bot dependency profile missing {source / name}')
    return source


def players_key(config=None):
    """Lock-addressed cache; an alternate profile includes its package manifest too."""
    source = players_source(config)
    if source == PLAYERS_SRC:
        return common.sha256(source / 'package-lock.json')[:16]  # preserve the published cache
    data = (source / 'package.json').read_bytes() + b'\0' + (source / 'package-lock.json').read_bytes()
    return hashlib.sha256(data).hexdigest()[:16]


def players_dir(config=None):
    return common.cache_home() / 'players' / players_key(config)


def players_ok(config=None):
    try:
        key = players_key(config)
    except SystemExit:  # no profile, so nothing installed from it; install_players says what is wrong
        return False
    stamp = common.cache_home() / 'players' / key / '.mc-ai-e2e-installed'
    return stamp.is_file() and stamp.read_text().strip() == key


def local_dependencies(source):
    """Packages of a lock that npm would take from the profile directory (file: and links)."""
    packages = common.read_json(source / 'package-lock.json', {}).get('packages', {})
    return sorted(name.rsplit('node_modules/', 1)[-1] for name, p in packages.items()
                  if p.get('link') or str(p.get('resolved', '')).startswith('file:'))


def install_players(config=None):
    """npm ci of the chosen immutable lock into an isolated cache; custom profiles are opt-in."""
    if players_ok(config):
        return
    source, dest = players_source(config), players_dir(config)
    local = local_dependencies(source)
    if local:  # only the two files are copied and hashed, so npm would not find these
        raise SystemExit(f'setup: {source / "package-lock.json"} has local dependencies ({", ".join(local)}); '
                         'pin a registry version or an immutable URL')
    part = dest.with_name(dest.name + '.part')
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    for name in ('package.json', 'package-lock.json'):
        shutil.copy2(source / name, part / name)
    npm = ['npm', 'ci', '--no-audit', '--no-fund', '--omit=dev', '--prefix', str(part)]
    # Prerelease dependencies must be build-ready. Do not silently execute
    # custom package install scripts or change the configured lock.
    if source != PLAYERS_SRC:
        npm.insert(2, '--ignore-scripts')
    if shutil.which('t3-build'):
        npm = ['t3-build', *npm]
    say(f'installing the bot players\' dependencies (lock {players_key(config)})')
    subprocess.run(npm, check=True, cwd=part)
    (part / '.mc-ai-e2e-installed').write_text(players_key(config) + '\n')
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(part, dest)


def player_compatibility(config):
    """Inspect actual installed version support, not a version-label-only match."""
    root = players_dir(config)
    version = config['minecraft']['version']
    if not players_ok(config):
        return False, f'bot dependency lock {players_key(config)} not installed'
    try:
        result = subprocess.run(['node', str(PLAYERS_SRC / 'check-version.cjs'), str(root), version],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f'bot capability probe could not run: {e}'
    detail = result.stdout.strip() or result.stderr.strip() or 'bot capability probe returned no detail'
    return result.returncode == 0, detail


def camera_compatibility(config):
    camera = config['camera']
    if not camera.get('enabled', True):
        return False, 'camera disabled for this run (bot-only)'
    with open(common.BASE_CONFIG, 'rb') as f:
        base = tomllib.load(f)
    stock = base['camera']['minecraft_version']
    version = config['minecraft']['version']
    pinned = camera.get('minecraft_version', stock)
    if version != pinned:
        return False, f'camera mods pinned for {pinned}, not {version}; disable camera or pin matching client mods'
    if version != stock and any(config['tools'][name]['sha256'] == base['tools'][name]['sha256']
                                for name in CAMERA_MODS):
        return False, f'camera version {version} still uses a stock {stock} mod pin; pin every compatible mod'
    return True, f'camera explicitly configured for {version}'


def resolve_paper_build(config):
    """Return (build number, download url, sha256) for the configured Paper build."""
    mc, build = config['minecraft']['version'], str(config['paper']['build'])
    url = config['paper']['api'].format(mc=mc, build=build)
    try:
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
        download = data['downloads']['server:default']
        return int(data['id']), download['url'], download['checksums']['sha256']
    except (OSError, ValueError, KeyError) as e:
        cached = sorted(paper_dir(config).glob('paper-*.jar'),
                        key=lambda p: int(p.stem.split('-')[1]))
        if build == 'latest' and cached:
            say(f'PaperMC API unreachable ({e}); using cached {cached[-1].name}')
            return int(cached[-1].stem.split('-')[1]), None, None
        if build.isdigit() and (paper_dir(config) / f'paper-{build}.jar').is_file():
            return int(build), None, None
        raise SystemExit(f'setup: cannot resolve Paper build {build}: {e}')


def published_java_minimum(config):
    """The Java version PaperMC requires for the Minecraft version; None when its API does not say."""
    url = config['paper']['api'].split('/builds/')[0].format(mc=config['minecraft']['version'], build='')
    try:
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            return int(json.load(response)['version']['java']['version']['minimum'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def paper_dir(config):
    return common.cache_home() / 'paper' / config['minecraft']['version']


def resolved_path(config):
    return paper_dir(config) / 'resolved.json'


def cached_paper(config):
    """The resolved build recorded by the last setup, when it still matches the configured
    paper.build and its jar is present; None otherwise. Needs no network."""
    rec = common.read_json(resolved_path(config))
    if not rec or str(rec.get('requested')) != str(config['paper']['build']):
        return None
    jar = paper_dir(config) / f'paper-{rec["build"]}.jar'
    return rec if jar.is_file() else None


def install_paper(config, refresh=False):
    """Return (build, jar, record). Only a refresh (or a cache that does not hold the configured
    build yet) asks the PaperMC API; a warm `up` reads paper/<mc>/resolved.json instead."""
    rec = None if refresh else cached_paper(config)
    if rec is None:
        build, url, sha = resolve_paper_build(config)
        jar = paper_dir(config) / f'paper-{build}.jar'
        if url:
            fetch(url, jar, sha)
        java_minimum = ((published_java_minimum(config) if url else None)
                        or common.read_json(resolved_path(config), {}).get('java_minimum'))
        rec = {'requested': str(config['paper']['build']), 'build': build,
               'sha256': sha or common.sha256(jar), 'url': url, 'resolved_at': time.strftime('%FT%T%z'),
               'java_minimum': java_minimum}
        common.write_json(resolved_path(config), rec)
    return rec['build'], paper_dir(config) / f'paper-{rec["build"]}.jar', rec


def java():
    return shutil.which('java') or '/usr/bin/java'


def java_compatibility(config):
    """Compare the host's Java with paper.min_java and the minimum install_paper recorded."""
    published = common.read_json(resolved_path(config), {}).get('java_minimum')
    wanted = max(int(config['paper'].get('min_java', 21)), int(published or 0))
    try:
        result = subprocess.run([java(), '-version'], capture_output=True, text=True, timeout=10)
        m = re.search(r'version "(\d+)', result.stdout + result.stderr)
        actual = int(m.group(1)) if m else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        actual = 0
    return actual >= wanted, f'Java {actual or "unavailable"}; requires Java {wanted}+'


def client_main():
    return common.cache_home() / 'client-main'


def client_version(config):
    return f'{config["client"]["loader"]}:{config["minecraft"]["version"]}'


def install_client(config):
    main = client_main()
    stamp = main / f'.mc-ai-e2e-installed-{client_version(config).replace(":", "-")}'
    if stamp.is_file():
        return
    seed_path = config['tools'].get('client_main', {}).get('seed')
    seed = common.expand(seed_path) if seed_path else None
    if seed and not main.is_dir() and (seed / 'versions').is_dir():
        say(f'copying the client install from {seed}')
        shutil.copytree(seed, main.with_name('client-main.part'), symlinks=True)
        os.replace(main.with_name('client-main.part'), main)
    scratch = common.cache_home() / 'client-install'
    scratch.mkdir(parents=True, exist_ok=True)
    say(f'installing client {client_version(config)} (portablemc start --dry)')
    subprocess.run([str(common.cache_home() / 'bin' / 'portablemc'), '--main-dir', str(main),
                    'start', '--dry', '--jvm', java(), '--mc-dir', str(scratch),
                    client_version(config)], check=True, stdout=subprocess.DEVNULL)
    shutil.rmtree(scratch, ignore_errors=True)
    stamp.write_text(time.strftime('%F %T') + '\n')


def client_mappings(config):
    """Mojang's client mappings for the camera's version: `packets` turns the intermediary names
    the camera's packets carry (class_9836) into Mojang names (ServerboundClientTickEndPacket)."""
    return common.cache_home() / 'mappings' / f'{config["minecraft"]["version"]}-client.txt'


def intermediary_jar(config):
    version = config['minecraft']['version']
    return client_main() / 'libraries' / 'net' / 'fabricmc' / 'intermediary' / version / f'intermediary-{version}.jar'


def install_mappings(config):
    """Download the client mappings the installed version JSON names, verified by its sha1."""
    dest = client_mappings(config)
    if dest.is_file():
        return
    version = config['minecraft']['version']
    info = common.read_json(client_main() / 'versions' / version / f'{version}.json', {})
    download = info.get('downloads', {}).get('client_mappings')
    if not download:
        say(f'no client mappings for {version}: packet captures keep intermediary names')
        return
    part = fetch(download['url'], dest.with_name(dest.name + '.download'))
    actual = common.sha1(part)
    if actual != download['sha1']:
        part.unlink()
        raise SystemExit(f'setup: sha1 mismatch for {download["url"]}: expected {download["sha1"]}, got {actual}')
    os.replace(part, dest)


def template_dir(config, build):
    return common.cache_home() / 'server-template' / f'{config["minecraft"]["version"]}-{build}'


TEMPLATE_STAMP = '.mc-ai-e2e-template-ok'


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def template_heap(paper):
    """-Xmx of the template boot: the larger of `template_heap` and `heap`."""
    heaps = [paper['heap']] + ([paper['template_heap']] if paper.get('template_heap') else [])
    return max(heaps, key=common.size_mb)


def build_template(config, build, jar, force=False):
    """Boot Paper once without plugins and stop it cleanly, leaving a warm server dir."""
    dest = template_dir(config, build)
    if (dest / TEMPLATE_STAMP).is_file() and not force:
        return dest
    part = dest.with_name(dest.name + '.part')
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    os.link(jar, part / 'paper.jar')
    (part / 'eula.txt').write_text('eula=true\n')
    (part / 'bukkit.yml').write_text(render.render_bukkit_settings(config['bukkit']))
    props = render.server_overrides(config, {'server': free_port(), 'rcon': free_port()},
                                    os.urandom(12).hex())
    props['enable-rcon'] = 'false'
    (part / 'server.properties').write_text(render.render_properties('', props))
    tmp = part / 'tmp'
    tmp.mkdir()
    say(f'building server template {dest.name} (first Paper boot, about a minute)')
    log = open(part / 'boot.log', 'w')
    proc = subprocess.Popen([java(), f'-Xmx{template_heap(config["paper"])}', *config['paper']['jvm_args'],
                             f'-Djava.io.tmpdir={tmp}', '-jar', 'paper.jar', '--nogui'],
                            cwd=part, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 600
    try:
        while 'Done (' not in (part / 'boot.log').read_text(errors='replace'):
            if proc.poll() is not None or time.time() > deadline:
                raise SystemExit(f'setup: template boot failed, see {part / "boot.log"}')
            time.sleep(1)
        proc.stdin.write(b'stop\n')
        proc.stdin.flush()
        proc.wait(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
        log.close()
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(part / 'logs', ignore_errors=True)
    (part / TEMPLATE_STAMP).write_text(f'paper {build}\n')
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(part, dest)
    return dest


def setup(config, quiet_if_ready=False, refresh=False, need_players=True):
    """Install everything; return {'paper_build', 'paper_jar', 'template', 'paper', 'players_lock',
    'players_modules', 'players_problem'}. Serialised by flock. Without refresh, a complete cache is
    used as is: no API call and no download.

    A camera whose mods do not match the Minecraft version is left out: bots do not need it, and
    whatever asks for the camera is refused. need_players=False (a server-only run) reports bots
    that cannot speak the version as 'players_problem' instead of failing."""
    home = common.cache_home()
    problem = common.cache_home_problem(home)
    if problem:
        raise SystemExit(f'setup: {problem}')
    ok, detail = java_compatibility(config)
    if not ok:
        raise SystemExit(f'setup: {detail}')
    home.mkdir(parents=True, exist_ok=True)
    with open(home / '.setup.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say('another setup is running; waiting for it')
            fcntl.flock(lock, fcntl.LOCK_EX)
        with_camera, detail = camera_compatibility(config)
        if not with_camera and not quiet_if_ready:
            say(f'camera not installed, bot players only: {detail}')
        # Also for a server-only run: `player add` may give it a bot later.
        install_players(config)
        ok, detail = player_compatibility(config)
        players_problem = None if ok else f'exact bot protocol unavailable: {detail}'
        if players_problem and need_players:
            raise SystemExit(f'setup: {players_problem}')
        if with_camera:
            install_binary(config, 'portablemc', '/portablemc')
            install_binary(config, 'ffmpeg', '/ffmpeg')
            for name in CAMERA_MODS:
                tool = config['tools'][name]
                fetch(tool['url'], mod_jar(config, name), tool.get('sha256'), tool.get('seed'))
            install_mcdev(config)
        if refresh:
            from . import slots
            held = slots.describe_holders(max(1, int(config['limits']['slots'])))
            if held:  # runs symlink libraries/ and versions/ from the template being replaced
                raise SystemExit(f'setup --refresh: stop the running runs first ({held})')
        resolving = refresh or cached_paper(config) is None
        build, jar, rec = install_paper(config, refresh)
        if resolving:  # PaperMC's own Java minimum is known only now
            ok, detail = java_compatibility(config)
            if not ok:
                raise SystemExit(f'setup: Paper {config["minecraft"]["version"]}: {detail}')
        if with_camera:
            install_client(config)
            install_mappings(config)
        template = build_template(config, build, jar, force=refresh)
    if not quiet_if_ready:
        say(f'ready: paper {build} (resolved {rec["resolved_at"]} from {rec["requested"]!r}), '
            f'template {template}')
    return {'paper_build': build, 'paper_jar': str(jar), 'template': str(template), 'paper': rec,
            'players_lock': players_key(config), 'players_modules': str(players_dir(config)),
            'players_problem': players_problem}


def ready_state(config):
    """Cheap check used by doctor/up: (ok, missing items)."""
    home, missing = common.cache_home(), []
    if camera_compatibility(config)[0]:  # otherwise setup leaves the camera out
        for name in ('portablemc', 'ffmpeg'):
            if not (home / 'bin' / name).is_file():
                missing.append(f'bin/{name}')
        missing += [f'mods/{name}' for name in CAMERA_MODS if not mod_jar(config, name).is_file()]
        if not mcdev_ok(config):
            missing.append('mcdev')
        if not list(client_main().glob('.mc-ai-e2e-installed-*')):
            missing.append('client-main')
        if not client_mappings(config).is_file():
            missing.append('mappings')
    if not players_ok(config):
        missing.append('players')
    if not list((home / 'server-template').glob(f'{config["minecraft"]["version"]}-*/{TEMPLATE_STAMP}')):
        missing.append('server-template')
    return not missing, missing

