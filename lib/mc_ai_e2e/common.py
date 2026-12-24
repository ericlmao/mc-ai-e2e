"""Paths, configuration, state files and small shared helpers."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
import tomllib

TOOL_DIR = Path(__file__).resolve().parents[2]
LIB_DIR = TOOL_DIR / 'lib'
BASE_CONFIG = TOOL_DIR / 'env' / 'base.toml'
SCRIPT = TOOL_DIR / 'bin' / 'mc-ai-e2e'
GUIDE = TOOL_DIR / 'docs' / 'guide.md'
VERSION_FILE = TOOL_DIR / 'VERSION'
PROJECT_CONFIG = Path('e2e') / 'env' / 'project.toml'
UID = os.getuid()
# Set by the global --project option; MC_AI_E2E_PROJECT takes precedence over it.
project_option = None


class NoProject(Exception):
    pass


def invocation():
    """How the caller runs mc-ai-e2e, for the commands it prints: a project wrapper exports
    MC_AI_E2E_ARGV0 (its own path as invoked, e.g. e2e/bin/mc-ai-e2e); else this checkout's script."""
    return os.environ.get('MC_AI_E2E_ARGV0') or str(SCRIPT)


def resume_command(args):
    """The command line that runs mc-ai-e2e again with args, as the caller would type it."""
    return shlex.join([invocation(), *map(str, args)])


def version():
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return 'unknown'


def git_toplevel(cwd=None):
    try:
        out = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True,
                             text=True, timeout=10, cwd=cwd)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def project_root(required=True):
    """The project under test: $MC_AI_E2E_PROJECT, else --project, else the git top level of the
    current directory. Raises NoProject when required and none is found, else returns None."""
    for value, source in ((os.environ.get('MC_AI_E2E_PROJECT'), 'MC_AI_E2E_PROJECT'),
                          (project_option, '--project')):
        if value:
            path = Path(os.path.expanduser(value)).resolve()
            if not path.is_dir():
                raise NoProject(f'{source} is not a directory: {value}')
            return path
    path = git_toplevel()
    if path is None and required:
        raise NoProject('no project: set MC_AI_E2E_PROJECT, pass --project <dir>, '
                        'or run inside the project\'s git checkout')
    return path


def cache_home():
    return Path(os.environ.get('MC_AI_E2E_HOME') or Path.home() / '.cache' / 'mc-ai-e2e')


def cache_home_problem(home=None):
    """Why the cache home cannot be used, or None. setup writes bin/, mods/, runs/ and more into
    it, so it must not be a git checkout (of this harness or anything else)."""
    home = Path(home or cache_home())
    for marker in ('.git', 'bin/mc-ai-e2e', 'lib/mc_ai_e2e'):
        if (home / marker).exists():
            return (f'{home} is a source checkout ({marker} exists), not a cache: clone mc-ai-e2e '
                    f'elsewhere, or set MC_AI_E2E_HOME to an empty directory')
    return None


def runs_dir():
    return cache_home() / 'runs'


def runtime_dir():
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{UID}'
    path = Path(base) / 'mc-ai-e2e'
    path.mkdir(parents=True, exist_ok=True)
    return path


def merge(base, override):
    """Deep-merge override into a copy of base: tables merge, every other value replaces."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def override_path():
    return Path(os.environ.get('MC_AI_E2E_CONFIG') or Path.home() / '.config' / 'mc-ai-e2e' / 'config.toml')


def load_config(project=None):
    """Tool env/base.toml, then the project's e2e/env/project.toml, then the host override."""
    with open(BASE_CONFIG, 'rb') as f:
        config = tomllib.load(f)
    for path in ([Path(project) / PROJECT_CONFIG] if project else []) + [override_path()]:
        if path.is_file():
            with open(path, 'rb') as f:
                config = merge(config, tomllib.load(f))
    deps = config.get('players', {}).get('dependency_dir')
    if deps:
        # Snapshot absolute explicit project-scoped source so a detached supervisor never
        # resolves a prerelease lock against its different working directory.
        if project is None:  # set in the host file: a project profile means nothing outside one
            config['players']['dependency_dir'] = ''
            return config
        root = Path(project).resolve()
        source = (root / Path(deps).expanduser()).resolve()
        if not source.is_relative_to(root):
            raise SystemExit('players.dependency_dir must be inside the project root')
        config['players']['dependency_dir'] = str(source)
    return config


def size_mb(text):
    """'3500M' / '1G' / '512K' / '1024' (bytes) -> megabytes as int."""
    m = re.fullmatch(r'\s*(\d+)\s*([KMGT]?)\s*', str(text).upper())
    if not m:
        raise ValueError(f'bad size: {text!r}')
    n, unit = int(m.group(1)), m.group(2)
    return int({'': n / 2**20, 'K': n / 1024, 'M': n, 'G': n * 1024, 'T': n * 1024**2}[unit])


def expand(path):
    return Path(os.path.expanduser(str(path)))


def sha1(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def write_json(path, data):
    """Atomically replace path with data as JSON (temp file + rename)."""
    path = Path(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def now():
    return round(time.time(), 3)


def new_run_id():
    return time.strftime('%m%d-%H%M%S') + '-' + os.urandom(2).hex()


def unit_name(run_id):
    return f'mc-ai-e2e-{run_id}'


def strip_colours(text):
    return re.sub('§.', '', text)


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child counts as dead
        return Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1][0] != 'Z'
    except (OSError, IndexError):
        return False
