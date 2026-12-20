"""Module manifests (<project>/e2e/env/modules/<key>.toml): which jars, overlay and console
commands a Gradle module's test run needs. `mc-ai-e2e up --module <gradle path>` reads one.

    module = ":plugins:exampleshop"
    jar = "ExampleShop.jar"          # required: file name under <project>/build/libs/
    plugin = "ExampleShop"           # Bukkit name; up requires its "Enabling" log line
    overlay = "e2e/fixtures/<dir>"     # relative to the project root, copied over the server root
    ready_commands = ["..."]           # extra console commands once the server is ready
    sources = ["plugins/<dir>"]        # optional: what makes the jar stale (project-relative)
    heap = "512M"                      # optional: raise [paper] heap for runs with this module
    memory_high = "450M"               # optional: raise the idle memory cap ("0" turns it off)
    [[companion]]                      # other jars built from this project
    module = ":plugins:<...>"
    jar = "<Name>.jar"
    plugin = "<Name>"                  # optional: also required to enable
    sources = ["..."]                  # optional, as above
    [[download]]                       # third-party jars, cached by sha256
    name = "PlayerPoints"              # installed as <name>.jar; also required to enable
    url = "https://..."
    sha256 = "<64 hex>"                # required

<key> is the Gradle path without the project's [project] module_prefix and with ':' replaced
by '-'. A jar that is missing or older than its sources is an error naming the Gradle task to
run; mc-ai-e2e never runs Gradle itself. Without `sources` the sources are the product directory:
the module_prefix's directory plus the first path segment after it (plugins/shop for
:plugins:shop:shop-server with prefix :plugins:), so a change in a shaded sibling module
also marks the jar stale. With several manifests in one run, the largest heap and memory_high
(of the manifests and the configuration) win; see memcap.largest_heap and largest_cap."""
import os
from pathlib import Path
import re
import tomllib

from . import common, memcap

MODULES_DIR = Path('e2e') / 'env' / 'modules'  # relative to the project root
MODULE_RE = re.compile(r'(?::[A-Za-z0-9_.-]+)+')
SKIP_DIRS = {'build', '.gradle', 'out', 'bin', '.idea'}


class ManifestError(Exception):
    pass


def normal_prefix(prefix):
    """'' or ':plugins' / ':plugins:' -> '' or ':plugins:' (a Gradle path prefix ending in ':')."""
    prefix = (prefix or '').strip()
    if not prefix:
        return ''
    prefix = prefix.rstrip(':') + ':'
    if not MODULE_RE.fullmatch(prefix[:-1]):
        raise ManifestError(f'[project] module_prefix is not a Gradle path prefix: {prefix!r}')
    return prefix


def check_module(module, prefix=''):
    """Raise unless module is a Gradle path under prefix with at least one segment after it."""
    prefix = normal_prefix(prefix)
    if not MODULE_RE.fullmatch(module or '') or not module.startswith(prefix or ':') \
            or len(module) <= len(prefix):
        raise ManifestError(f'not a {prefix or ":"}<...> Gradle path: {module!r}')
    return module


def key_for(module, prefix=''):
    """With prefix ':plugins:': ':plugins:shop:shop-server' -> 'shop-shop-server'."""
    prefix = normal_prefix(prefix)
    check_module(module, prefix)
    return module[len(prefix):].lstrip(':').replace(':', '-')


def path_for(module, modules_dir, prefix=''):
    return Path(modules_dir) / f'{key_for(module, prefix)}.toml'


def gradle_task(module):
    return f'{module}:shadowJar'


def module_dir(module, root):
    return Path(root) / module[1:].replace(':', '/')


def _jar_name(value, where):
    if not isinstance(value, str) or not value.endswith('.jar') or '/' in value or value.startswith('.'):
        raise ManifestError(f'{where}: jar must be a file name ending in .jar, got {value!r}')
    return value


def _str(table, key, where, required=False):
    value = table.get(key)
    if value is None:
        if required:
            raise ManifestError(f'{where}: {key} is required')
        return None
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f'{where}: {key} must be a non-empty string')
    return value


def _sources(table, where):
    value = table.get('sources')
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(
            isinstance(v, str) and v.strip() and not os.path.isabs(v) for v in value):
        raise ManifestError(f'{where}: sources must be a non-empty list of project-relative paths')
    return value


def _size(table, key, where, cap=False):
    """A heap or memory_high size string; for memory_high "" and "0" (cap off) are valid too."""
    value = table.get(key)
    if value is None:
        return None
    try:
        ok = isinstance(value, str) and ((cap and memcap.parse_cap(value) is None) or common.size_mb(value) > 0)
    except ValueError:
        ok = False
    if not ok:
        raise ManifestError(f'{where}: {key} must be a size such as "512M" or "1G"'
                            + (' ("0" turns the cap off)' if cap else '') + f', got {value!r}')
    return value


def parse(data, module, where='manifest', prefix=''):
    """Validate a loaded manifest table; return it normalised (lists always present)."""
    known = {'module', 'jar', 'plugin', 'overlay', 'ready_commands', 'sources', 'companion', 'download',
             'heap', 'memory_high'}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ManifestError(f'{where}: unknown key(s) {", ".join(unknown)}')
    if data.get('module', module) != module:
        raise ManifestError(f'{where}: module is {data["module"]!r}, expected {module!r}')
    out = {'module': module, 'jar': _jar_name(_str(data, 'jar', where, True), where),
           'plugin': _str(data, 'plugin', where), 'overlay': _str(data, 'overlay', where),
           'ready_commands': data.get('ready_commands', []), 'sources': _sources(data, where),
           'heap': _size(data, 'heap', where), 'memory_high': _size(data, 'memory_high', where, cap=True),
           'companion': [], 'download': []}
    if not isinstance(out['ready_commands'], list) or not all(
            isinstance(c, str) and c.strip() for c in out['ready_commands']):
        raise ManifestError(f'{where}: ready_commands must be a list of strings')
    for i, comp in enumerate(data.get('companion', [])):
        w = f'{where}: companion[{i}]'
        mod = _str(comp, 'module', w, True)
        try:
            check_module(mod, prefix)
        except ManifestError as e:
            raise ManifestError(f'{w}: {e}') from e
        out['companion'].append({'module': mod, 'jar': _jar_name(_str(comp, 'jar', w, True), w),
                                 'plugin': _str(comp, 'plugin', w), 'sources': _sources(comp, w)})
    for i, dl in enumerate(data.get('download', [])):
        w = f'{where}: download[{i}]'
        name, url, sha = _str(dl, 'name', w, True), _str(dl, 'url', w, True), _str(dl, 'sha256', w, True)
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
            raise ManifestError(f'{w}: bad name {name!r}')
        if not url.startswith('https://'):
            raise ManifestError(f'{w}: url must be https')
        if not re.fullmatch(r'[0-9a-f]{64}', sha):
            raise ManifestError(f'{w}: sha256 must be 64 lower-case hex digits')
        out['download'].append({'name': name, 'url': url, 'sha256': sha,
                                'plugin': _str(dl, 'plugin', w) or name})
    return out


def load(module, root, prefix=''):
    path = path_for(module, Path(root) / MODULES_DIR, prefix)
    if not path.is_file():
        raise ManifestError(f'no manifest for {module}: create {path}')
    try:
        with open(path, 'rb') as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ManifestError(f'{path}: {e}') from e
    return path, parse(data, module, str(path), prefix)


def newest_source(directory):
    """(mtime, path) of the newest file under directory (or of the file itself), skipping
    build output dirs."""
    best = (0.0, None)
    if os.path.isfile(directory):
        return os.stat(directory).st_mtime, str(directory)
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            if mtime > best[0]:
                best = (mtime, path)
    return best


def product_dir(module, root, prefix=''):
    """<prefix dir>/<first segment after the prefix>: the whole product family, so a change in a
    shaded sibling module (shop-api next to shop-server) also marks the jar stale."""
    prefix = normal_prefix(prefix)
    first = module[len(prefix):].lstrip(':').split(':')[0]
    return Path(root).joinpath(*[p for p in prefix.split(':') if p], first)


def built_jar(module, jar, root, prefix='', sources=None):
    """Path of a module's shadow jar under build/libs/, or ManifestError naming the task.
    sources (project-relative) override the product directory; a directory that does not
    exist contributes nothing."""
    path = Path(root) / 'build' / 'libs' / jar
    task = gradle_task(module)
    if not path.is_file():
        raise ManifestError(f'{jar} is missing from {path.parent}; build it with: '
                            f'rtk proxy t3-build ./gradlew {task}')
    dirs = [Path(root) / s for s in sources] if sources else [product_dir(module, root, prefix)]
    mtime, newest = max((newest_source(d) for d in dirs if d.exists()),
                        key=lambda t: t[0], default=(0.0, None))
    if mtime > path.stat().st_mtime:
        raise ManifestError(f'{jar} is older than {os.path.relpath(newest, root)}; rebuild it with: '
                            f'rtk proxy t3-build ./gradlew {task}')
    return path


def plugin_name(jar):
    """The plugin name declared in a jar's paper-plugin.yml or plugin.yml, or None."""
    import zipfile
    try:
        with zipfile.ZipFile(jar) as z:
            for entry in ('paper-plugin.yml', 'plugin.yml'):
                if entry in z.namelist():
                    m = re.search(r'^name:\s*[\'"]?([A-Za-z0-9_.-]+)', z.read(entry).decode('utf-8', 'replace'), re.M)
                    if m:
                        return m.group(1)
    except (OSError, zipfile.BadZipFile):
        pass
    return None


def build_commit(jar):
    """The commit a jar was built from (its manifest's Build-Commit attribute), or None."""
    import zipfile
    try:
        with zipfile.ZipFile(jar) as z:
            text = z.read('META-INF/MANIFEST.MF').decode('utf-8', 'replace')
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    m = re.search(r'^(?:[A-Za-z0-9]+-)?Build-Commit:\s*(\S+)', text, re.M)
    return m.group(1) if m else None


def required_plugins(m):
    names = [m['plugin']] + [c['plugin'] for c in m['companion']] + [d['plugin'] for d in m['download']]
    return [n for n in names if n]
