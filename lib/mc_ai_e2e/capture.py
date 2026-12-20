"""Packet capture and resource reload on the camera; the pure parts are covered by the tests.

Packet capture: Fabric Packet Logger ([tools.packet_logger]) is installed on the camera with
logging off. `packets R start` turns it on through DebugBridge (lib/groovy/packets.groovy); it
writes one file per join under <camera>/client/packet-logger/. `packets R stop` (and the end of
the lease) turns it off and concatenates those files into <evidence>/<name>.packets.log.

Reload: `reload R [--pack PATH]` reloads the client's resource packs as F3+T does (core shaders,
post effects, textures), with the run's own pack copied to <camera>/client/resourcepacks/ and
selected on top. The camera removes that pack when the lease ends (camera.RESET).
"""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import zipfile

from . import camera, common, setup

# [12:34:56.789] [S2C] InventoryS2CPacket {...}
LINE = re.compile(r'^\[[\d:.]+\] \[(S2C|C2S)\] (\S+)')
# A vanilla client log line at WARN or ERROR: [12:34:56] [Render thread/ERROR]: ...
PROBLEM = re.compile(r'^\[[\d:.]+\] \[[^\]]*/(WARN|ERROR)\]')
# What the headless camera logs on every reload or join (no sound device, offline account).
NOISE = re.compile(r'Error starting SoundSystem|Failed to retrieve profile key pair')


# Intermediary names the logger prints for classes and fields it has no name of its own for.
TOKEN = re.compile(r'\b(?:class|field|comp)_\d+\b')


def collect(src_dir, dest, names=None, only=()):
    """Concatenate the logger's files (oldest first; one per join, so a rejoin or a server
    restart adds one) into dest with intermediary names replaced from `names`, keeping only
    packets whose name contains an entry of `only` (all without), delete them, and summarise
    dest."""
    src_dir, dest = Path(src_dir), Path(dest)
    files = sorted(src_dir.glob('packets_*.log')) if src_dir.is_dir() else []
    dest.parent.mkdir(parents=True, exist_ok=True)
    keep = True
    with open(dest, 'w', encoding='utf-8', newline='') as out:
        for f in files:
            with open(f, encoding='utf-8', errors='replace', newline='') as src:
                for line in src:
                    line = translate(line, names) if names else line
                    m = LINE.match(line)
                    if m:
                        keep = not only or any(o in m[2] for o in only)
                    elif line.startswith(('[', '=')) or not line.strip():
                        keep = True  # the logger's headers; a packet's data never starts a line
                    if keep:
                        out.write(line)
    for f in files:
        f.unlink(missing_ok=True)
    return {**summarize(dest), 'files': len(files), 'names': 'mojang' if names else 'intermediary'}


def translate(line, names):
    return TOKEN.sub(lambda m: names.get(m[0], m[0]), line)


def build_names(tiny, proguard):
    """{intermediary name: Mojang name} for classes (the simple name, Outer.Inner for a nested
    one) and fields, joined on the obfuscated names of Fabric's intermediary tiny v1 file and
    Mojang's ProGuard client mappings."""
    named, fields, owner = {}, {}, None
    for line in proguard.splitlines():
        if not line or line.startswith('#'):
            continue
        if not line.startswith(' '):
            name, _, obf = line.rstrip(':').partition(' -> ')
            owner = obf
            named[obf] = name.rsplit('.', 1)[-1].replace('$', '.')
        elif '(' not in line and ' -> ' in line:
            decl, _, obf = line.strip().partition(' -> ')
            fields[(owner, obf)] = decl.rsplit(' ', 1)[-1]
    out = {}
    for line in tiny.splitlines():
        parts = line.split('\t')
        if parts[0] == 'CLASS' and len(parts) == 3 and parts[1] in named:
            out[parts[2].rsplit('/', 1)[-1].rsplit('$', 1)[-1]] = named[parts[1]]
        elif parts[0] == 'FIELD' and len(parts) == 5 and (parts[1], parts[3]) in fields:
            out[parts[4]] = fields[(parts[1], parts[3])]
    return out


def load_names(config):
    """The name table for the camera's version, built once from the installed intermediary jar
    and client mappings and cached next to them; None when either is missing."""
    mappings, jar = setup.client_mappings(config), setup.intermediary_jar(config)
    cache = mappings.with_name(mappings.name.replace('-client.txt', '-names.json'))
    names = common.read_json(cache)
    if names:
        return names
    if not mappings.is_file() or not jar.is_file():
        return None
    with zipfile.ZipFile(jar) as z:
        tiny = z.read('mappings/mappings.tiny').decode()
    names = build_names(tiny, mappings.read_text())
    part = cache.with_name(cache.name + '.part')
    part.write_text(json.dumps(names))
    os.replace(part, cache)
    return names


def summarize(path):
    """{path, packets, s2c, c2s, size_bytes, top: [[direction name, count], ...]} of a capture."""
    counts, names = Counter(), Counter()
    with open(path, errors='replace') as f:
        for line in f:
            m = LINE.match(line)
            if m:
                counts[m[1]] += 1
                names[f'{m[1]} {m[2]}'] += 1
    return {'path': str(path), 'packets': sum(counts.values()), 's2c': counts['S2C'], 'c2s': counts['C2S'],
            'size_bytes': Path(path).stat().st_size, 'top': [list(x) for x in names.most_common(8)]}


def format_summary(r):
    top = ', '.join(f'{name} {n}' for name, n in r.get('top') or [])
    return (f'{r["path"]}: {r["packets"]} packets (S2C {r["s2c"]}, C2S {r["c2s"]}), {r["size_bytes"]} bytes'
            + (f', {r["seconds"]} s' if r.get('seconds') is not None else '') + (f'\ntop: {top}' if top else ''))


def only_list(names):
    """--only values (repeatable, comma-separated) -> the parts of packet names to keep; [] keeps
    every packet."""
    out = [n.strip() for item in names or () for n in item.split(',') if n.strip()]
    for n in out:
        if not re.fullmatch(r'[A-Za-z0-9_$]+', n):
            raise ValueError(f'bad packet name {n!r} (part of a Mojang class name such as '
                             f'ClientboundContainerSetContentPacket)')
    return out


# ---- reload --pack ---------------------------------------------------------------------------
def pack_base(run_id):
    return camera.PACK_PREFIX + re.sub(r'[^\w.-]', '_', run_id)


def pack_name(run_id, source):
    """The file or directory name of run_id's pack in the camera: a zip stays a zip."""
    return pack_base(run_id) + ('.zip' if Path(source).is_file() else '')


def check_pack(source):
    """Raise ValueError unless source is a resource pack: a directory or zip with pack.mcmeta."""
    source = Path(source)
    if source.is_dir():
        if not (source / 'pack.mcmeta').is_file():
            raise ValueError(f'{source} has no pack.mcmeta')
        return
    if not source.is_file():
        raise ValueError(f'no such pack {source}')
    try:
        with zipfile.ZipFile(source) as z:
            if 'pack.mcmeta' not in z.namelist():
                raise ValueError(f'{source} has no pack.mcmeta at its root')
    except zipfile.BadZipFile:
        raise ValueError(f'{source} is neither a directory nor a zip')


def install_pack(run_id, source, dest_dir):
    """Copy the pack into dest_dir under the run's name (replacing an earlier copy, zip or
    directory); return the client's pack id, file/<name>."""
    check_pack(source)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for old in (pack_base(run_id), pack_base(run_id) + '.zip'):
        p = dest_dir / old
        shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink(missing_ok=True)
    name = pack_name(run_id, source)
    if Path(source).is_dir():
        shutil.copytree(source, dest_dir / name)
    else:
        shutil.copyfile(source, dest_dir / name)
    return f'file/{name}'


def log_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def problems_since(path, offset, limit=20):
    """WARN and ERROR lines the client logged after offset (the log restarted: from its start),
    each with the lines that continue it (a stack trace or a shader compiler message)."""
    try:
        with open(path, 'rb') as f:
            if f.seek(0, 2) >= offset:
                f.seek(offset)
            else:
                f.seek(0)
            text = f.read().decode(errors='replace')
    except OSError:
        return []
    out, keep = [], False
    for line in text.splitlines():
        if line.startswith('['):
            keep = bool(PROBLEM.match(line)) and not NOISE.search(line)
        elif re.match(r'\s+(at |\.\.\. \d+ more)', line):
            continue  # stack frames: the exception lines say what failed
        if keep and line.strip():
            out.append(line[:300])
    return out[-limit:]


def pack_summary(ids):
    """The selected packs that are not a mod's own (Fabric API alone adds about 45)."""
    own = [i for i in ids if i == 'vanilla' or '/' in i or i in ('programmer_art', 'high_contrast')]
    rest = len(ids) - len(own)
    return ', '.join(own) + (f' (+{rest} mod packs)' if rest else '')
