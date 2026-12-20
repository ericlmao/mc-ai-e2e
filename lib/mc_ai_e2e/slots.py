"""Run slots, memory admission (the same formula as ~/.local/bin/t3-build) and port plan."""
import fcntl
import os
from pathlib import Path
import re
import socket
import time

from . import common


def slot_path(i):
    return common.runtime_dir() / f'slot.{i}.lock'


def agents_cgroup(config):
    """The cgroup whose memory budget the runs share, or None when none is configured."""
    raw = config['limits'].get('agents_cgroup') or ''
    return Path(raw.format(uid=common.UID)) if raw else None


def admission_from(current, high_text, stat_text, reserve_mb, margin_mb):
    """Pure admission maths: return (admit, explanation).

    non-file memory (current - active_file - inactive_file) + reserve <= memory.high - margin.
    """
    if high_text.strip() == 'max':
        return False, 'memory.high is max'
    stat = dict(line.split() for line in stat_text.splitlines() if line.strip())
    anon = current - int(stat['active_file']) - int(stat['inactive_file'])
    need = anon + reserve_mb * 2**20
    limit = int(high_text) - margin_mb * 2**20
    mib = lambda n: f'{n / 2**20:.0f} MiB'
    return need <= limit, (f'non-file {mib(anon)} + reserve {reserve_mb} MiB = {mib(need)} '
                           f'vs memory.high - margin = {mib(limit)}')


def meminfo_available_mb(text):
    for line in text.splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) // 1024
    raise ValueError('MemAvailable missing')


def admission(config, reserve_mb=None):
    """Admission of an extra slot (or of the camera); reserve_mb is what the starter needs
    (run_reserve_mb unless given; camera.reserve_mb for a cold camera)."""
    limits = config['limits']
    reserve = int(limits['run_reserve_mb'] if reserve_mb is None else reserve_mb)
    margin = int(limits['margin_mb'])
    cg = agents_cgroup(config)
    if cg is not None:
        try:
            return admission_from(int((cg / 'memory.current').read_text()),
                                  (cg / 'memory.high').read_text(),
                                  (cg / 'memory.stat').read_text(), reserve, margin)
        except (OSError, ValueError, KeyError):
            pass
    try:
        avail = meminfo_available_mb(Path('/proc/meminfo').read_text())
    except (OSError, ValueError) as e:
        return False, f'no agents cgroup and /proc/meminfo unreadable ({e})'
    return avail >= reserve + margin, (f'agents cgroup missing; MemAvailable {avail} MiB vs '
                                       f'reserve + margin = {reserve + margin} MiB')


def ports(config, slot):
    """The slot's server and RCON ports (the camera has the one DebugBridge port, camera.py)."""
    p = config['ports']
    return {'server': p['server_base'] + slot, 'rcon': p['rcon_base'] + slot}


def port_free(port, host='127.0.0.1'):
    """True when a listener could bind the port. SO_REUSEADDR as the JVM's listeners use it, so
    TIME_WAIT connections left by the previous run in this slot do not count as busy; a socket
    still listening does."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def port_open(port, host='127.0.0.1', timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def try_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def try_slot(i):
    return try_lock(slot_path(i))


def lock_holder(path):
    """(run_id, label, since) recorded by a lock's holder, or None if it is free."""
    fd = try_lock(path)
    if fd is not None:
        os.close(fd)
        return None
    try:
        run_id, label, since = Path(path).read_text().split()[:3]
        return run_id, label, float(since)
    except (OSError, ValueError):
        return '?', '?', time.time()


def holder(i):
    return lock_holder(slot_path(i))


def record_holder(fd, run_id, label):
    os.ftruncate(fd, 0)
    os.pwrite(fd, f'{run_id} {label or "-"} {time.time():.0f}\n'.encode(), 0)


def describe_holders(count):
    parts = []
    for i in range(count):
        h = holder(i)
        if h:
            label = h[1] if h[1] != '-' else ''
            parts.append(f'slot {i} held by {h[0]}{"/" + label if label else ""} '
                         f'for {time.time() - h[2]:.0f} s')
    return '; '.join(parts)


def acquire(config, run_id, label, on_wait, cancelled=lambda: False, reserve_mb=None):
    """Block until a slot is free and admitted; return (index, fd), or None once cancelled().

    on_wait(message) reports each change of the queue situation.
    """
    count = max(1, int(config['limits']['slots']))
    last = None
    while not cancelled():
        denied = None
        for i in range(count):
            fd = try_slot(i)
            if fd is None:
                continue
            admit, why = (True, '') if i == 0 else admission(config, reserve_mb)
            if admit:
                record_holder(fd, run_id, label)
                return i, fd
            denied = f'slot {i} free but memory admission denies it ({why})'
            os.close(fd)
        message = 'waiting for a slot, ' + '; '.join(
            x for x in (describe_holders(count), denied) if x)
        key = re.sub(r'for \d+ s|\(.*?\)', '', message)  # report changes, not the clock
        if key != last:
            on_wait(message)
            last = key
        time.sleep(1)


# ---- start-up serialisation ------------------------------------------------------------------
# A booting server needs about twice its idle memory until its cap is applied. At most
# limits.concurrent_starts runs may be between "server launch" and "memory cap applied" at once,
# so those peaks never stack: each holds one of these host-wide locks meanwhile.
def start_path(i):
    return common.runtime_dir() / f'start.{i}.lock'


def try_start(count, run_id, label):
    """One free start lock of count: (index, fd), or None when all are held."""
    for i in range(max(1, int(count))):
        fd = try_lock(start_path(i))
        if fd is not None:
            record_holder(fd, run_id, label)
            return i, fd
    return None


def describe_starts(count):
    parts = []
    for i in range(max(1, int(count))):
        h = lock_holder(start_path(i))
        if h:
            parts.append(f'{h[0]}{"/" + h[1] if h[1] != "-" else ""} for {max(0, time.time() - h[2]):.0f} s')
    return ', '.join(parts)


# ---- arrival order ---------------------------------------------------------------------------
# Waiters for a start lock or the camera lease register one file each (run id, arrival time, pid)
# and only the earliest live one tries the lock, so they are served in arrival order. A waiter
# whose process is gone is dropped by the next reader.
def queue_dir(name):
    path = common.runtime_dir() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def queue_join(name, run_id, **info):
    path = queue_dir(name) / f'{run_id}.json'
    common.write_json(path, {**info, 'run': run_id, 'since': time.time(), 'pid': os.getpid()})
    return path


def queue_live(name):
    """The live waiters of a queue, earliest first; files of dead waiters are removed."""
    out = []
    for p in queue_dir(name).glob('*.json'):
        w = common.read_json(p)
        if w and common.pid_alive(w.get('pid')):
            out.append(w)
        else:
            p.unlink(missing_ok=True)
    return sorted(out, key=lambda w: (w.get('since', 0), w.get('run', '')))


def first_in_line(live, run_id):
    """True when run_id may try the lock: nobody waits, or it is the earliest live waiter."""
    return not live or live[0].get('run') == run_id


def acquire_start(config, run_id, label, on_wait, cancelled=lambda: False):
    """Block until a start lock is free and every earlier waiter has had one; return its fd, or
    None once cancelled()."""
    count = int(config['limits'].get('concurrent_starts', 1) or 1)
    ticket = None
    try:
        while not cancelled():
            if first_in_line(queue_live('start-waiters'), run_id):
                got = try_start(count, run_id, label)
                if got is not None:
                    return got[1]
            if ticket is None:
                ticket = queue_join('start-waiters', run_id, label=label)
                on_wait(f"waiting for another run's start-up ({describe_starts(count)})")
            time.sleep(0.5)
        return None
    finally:
        if ticket is not None:
            ticket.unlink(missing_ok=True)


def release(fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
