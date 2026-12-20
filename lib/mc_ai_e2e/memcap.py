"""The server JVM's own cgroup inside the run unit, and its idle memory cap.

The run unit is started with Delegate=yes, so the supervisor may split its cgroup: it moves
itself (and with it the client, Xvfb, the bridge and ffmpeg it starts later) into a
`supervisor` leaf, starts the server in a `server` leaf with zswap writeback off, and the bot
host in a `players` leaf (accounting only, no cap). The unit's
memory.current and MemoryMax still cover both, and the server leaf's own files give the server's
memory, its compressed (zswap) share and its peak.

Once the server is ready and the player has joined (again after each restart), its cold pages
are reclaimed into zswap in small steps down to [paper] memory_high minus a headroom, and then
memory.high is set to the cap so they stay there. Setting the limit far below the usage in one
jump, or from boot, stalls the server for seconds; so does a cap with no room left under it: a
later allocation burst is then throttled at memory.high (CapPlan)."""
import errno
from pathlib import Path
import re

from . import common

LEAVES = ('supervisor', 'server', 'players')


def parse_cap(value):
    """[paper] memory_high -> megabytes, or None when the cap is off ("", "0", 0 or unset)."""
    if value is None or str(value).strip() in ('', '0'):
        return None
    mb = common.size_mb(value)
    return mb or None


def largest_heap(values):
    """The largest of several heap sizes ('448M', '1G'), as written; None when there are none."""
    values = [v for v in values if v not in (None, '')]
    return max(values, key=common.size_mb) if values else None


def largest_cap(values):
    """The largest of several memory_high values, as written. A value that turns the cap off
    counts as unlimited, so it wins: a module that cannot run capped is never capped."""
    values = [v for v in values if v is not None]
    if not values:
        return None
    for v in values:
        if parse_cap(v) is None:
            return v
    return max(values, key=parse_cap)


def next_reclaim(current, target, step):
    """Bytes to write to memory.reclaim next: at most step, never below target; 0 when done."""
    return max(0, min(step, current - target))


class CapPlan:
    """How the cap is reached ([paper] memory_cap_settle_s, memory_reclaim_step_mb,
    memory_reclaim_pause_s, memory_cap_headroom_mb): bytes and seconds."""

    def __init__(self, cap_mb, settle_s=8.0, step_mb=32, pause_s=0.5, headroom_mb=64):
        self.settle_s, self.pause_s = float(settle_s), float(pause_s)
        self.step = int(step_mb) << 20
        self.target = max(cap_mb - int(headroom_mb), cap_mb // 2) << 20

    @classmethod
    def from_config(cls, paper, cap_mb):
        return cls(cap_mb, paper.get('memory_cap_settle_s', 8), paper.get('memory_reclaim_step_mb', 32),
                   paper.get('memory_reclaim_pause_s', 0.5), paper.get('memory_cap_headroom_mb', 64))

    @staticmethod
    def progressed(before, after, asked):
        """A step that freed less than a quarter of what it asked for ends the reclaim: what is
        left is the working set, and squeezing it further only thrashes."""
        return before - after >= asked // 4


def reclaim_plan(current, target, step):
    """The steps from current down to target bytes when each one is fully reclaimed."""
    plan = []
    while (amount := next_reclaim(current, target, step)) > 0:
        plan.append(amount)
        current -= amount
    return plan


def read_int(path):
    try:
        text = Path(path).read_text().strip()
    except OSError:
        return None
    if text == 'max':
        return 'max'
    try:
        return int(text)
    except ValueError:
        return None


def stats(path):
    """Memory of a server cgroup, in MiB: current (memory.current, which includes the compressed
    pool), zswap (compressed bytes held in zswap), zswapped (what those pages were before
    compression), high (the cap, None when unlimited) and peak. {} when the cgroup is gone."""
    if not path or not Path(path).is_dir():
        return {}
    out = {}
    for key, name in (('current', 'memory.current'), ('zswap', 'memory.zswap.current'),
                      ('peak', 'memory.peak')):
        value = read_int(Path(path) / name)
        if isinstance(value, int):
            out[f'{key}_mb'] = value // 2**20
    high = read_int(Path(path) / 'memory.high')
    out['high_mb'] = high // 2**20 if isinstance(high, int) else None
    try:
        m = re.search(r'^zswapped (\d+)$', (Path(path) / 'memory.stat').read_text(), re.M)
        if m:
            out['zswapped_mb'] = int(m.group(1)) // 2**20
    except OSError:
        pass
    return out


def pressure_full_us(text):
    """memory.pressure -> the cumulative microseconds all of the cgroup's tasks were stalled on
    memory (the `full` line's total); None when the line is missing."""
    m = re.search(r'^full .*\btotal=(\d+)', text or '', re.M)
    return int(m.group(1)) if m else None


def events_high(text):
    """memory.events -> how often usage went over memory.high (each time throttles the cgroup)."""
    m = re.search(r'^high (\d+)$', text or '', re.M)
    return int(m.group(1)) if m else None


class CapGuard:
    """Raises a set cap when the server is throttled at it ([paper] memory_cap_guard_*): over
    window_s, all of its tasks stalled on memory for at least stall_ms while its usage went over
    memory.high. A capped server with two large plugins froze for 57 s at a later allocation
    burst (an AFK kick saving player data); a raise of step_mb ends such a stall within a second.
    Faulting cold pages back in after an idle stalls it too, but never pushes it over the cap."""

    def __init__(self, stall_ms=250, window_s=1.0, step_mb=64):
        self.stall_us, self.window_s, self.step = int(stall_ms) * 1000, float(window_s), int(step_mb) << 20
        self.samples = []  # (time, full_us, high_events)

    @classmethod
    def from_config(cls, paper):
        return cls(paper.get('memory_cap_guard_stall_ms', 250), paper.get('memory_cap_guard_window_s', 1.0),
                   paper.get('memory_cap_guard_step_mb', 64))

    def throttled(self, now, full_us, high_events):
        """Record one sample; True when the window shows a throttling stall (then starts over)."""
        if full_us is None or high_events is None:
            return False
        self.samples = [x for x in self.samples if now - x[0] <= self.window_s] + [(now, full_us, high_events)]
        first = self.samples[0]
        if full_us - first[1] >= self.stall_us and high_events > first[2]:
            self.samples = []
            return True
        return False

    def raised(self, high, current):
        """The new memory.high in bytes: a step above both the old cap and the current usage."""
        return max(high, current) + self.step


class Unavailable(Exception):
    pass


class ServerCgroup:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def create(cls, unit_cgroup):
        """Split the delegated unit cgroup into the supervisor and server leaves. Raises
        Unavailable (with the reason) when the unit is not delegated or has no memory controller."""
        unit = Path(unit_cgroup)
        try:
            if 'memory' not in (unit / 'cgroup.controllers').read_text().split():
                raise Unavailable(f'no memory controller in {unit}')
            for leaf in LEAVES:
                (unit / leaf).mkdir(exist_ok=True)
            for pid in (unit / 'cgroup.procs').read_text().split():
                try:
                    (unit / 'supervisor' / 'cgroup.procs').write_text(pid)
                except ProcessLookupError:
                    pass
            (unit / 'cgroup.subtree_control').write_text('+memory')
            server = unit / 'server'
            writeback = server / 'memory.zswap.writeback'
            if writeback.exists():  # compressed pages stay in RAM, never on the disk swap
                writeback.write_text('0')
        except OSError as e:
            raise Unavailable(f'cannot split {unit} ({e.strerror or e}; is the unit Delegate=yes?)') from e
        return cls(server)

    def launcher(self, leaf=None):
        """argv prefix that joins the server leaf (or the named sibling leaf, e.g. 'players' for
        the bot host), then execs the command (same pid)."""
        path = self.path if leaf is None else self.path.parent / leaf
        return ['/bin/sh', '-c', 'echo $$ > "$0" && exec "$@"', str(path / 'cgroup.procs')]

    def holds(self, pid):
        return str(pid) in (self.path / 'cgroup.procs').read_text().split()

    def current(self):
        value = read_int(self.path / 'memory.current')
        return value if isinstance(value, int) else None

    def set_high(self, value):
        """value in bytes, or 'max' to lift the cap."""
        (self.path / 'memory.high').write_text(str(value))

    def reclaim(self, amount):
        """Ask the kernel to reclaim amount bytes; False when it could not reclaim them all."""
        try:
            (self.path / 'memory.reclaim').write_text(str(amount))
            return True
        except OSError as e:
            if e.errno == errno.EAGAIN:
                return False
            raise

    def stats(self):
        return stats(self.path)

    def high(self):
        value = read_int(self.path / 'memory.high')
        return value if isinstance(value, int) else None

    def pressure_sample(self):
        """(full stall microseconds, memory.high events) so far; None for a missing file."""
        def text(name):
            try:
                return (self.path / name).read_text()
            except OSError:
                return ''
        return pressure_full_us(text('memory.pressure')), events_high(text('memory.events'))


def proc_rss_mb(pid):
    try:
        status = Path(f'/proc/{pid}/status').read_text()
        return int(re.search(r'VmRSS:\s+(\d+)', status).group(1)) // 1024
    except (OSError, AttributeError, TypeError):
        return None


def cgroup_rss_mb(path):
    """Resident set of every process in a cgroup and its descendants, in MiB; None when gone."""
    if not path or not Path(path).is_dir():
        return None
    total = 0
    for procs in Path(path).rglob('cgroup.procs'):
        try:
            pids = procs.read_text().split()
        except OSError:
            continue
        total += sum(proc_rss_mb(pid) or 0 for pid in pids)
    return total


def describe(cap):
    return 'off' if cap is None else f'{cap}M'

