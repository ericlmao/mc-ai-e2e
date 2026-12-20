"""The players of a run: names, which driver serves each one, and the bot host's socket.

Every player of a run joins as a protocol bot served by the run's bot host
(lib/players/bot-host.mjs). While the host's camera (camera.py) shows a player, its bot is
disconnected and the real client drives it instead. state.json keeps the list:
[{"name", "driver": "bot" | "client", "op"}], first player first."""
import re
from pathlib import Path

from . import uds

NAME = re.compile(r'[A-Za-z0-9_]{3,16}')
DEFAULT = 'e2e_tester'
DRIVERS = ('bot', 'client')


class PlayerError(Exception):
    """A one-line reason a player request failed."""


def check_name(name):
    """An offline-mode Minecraft name: 3-16 letters, digits or underscores."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise PlayerError(f'bad player name {name!r}: a Minecraft name has 3-16 characters, '
                          'letters, digits and _ only')
    return name


def plan(names, client=False, op=False):
    """`up` flags -> the run's player list, all bots (`up --client` hands the first one to the
    camera once it joined). Duplicate names (case-insensitive, as the server compares them) are
    rejected; --op ops the first player."""
    names = list(names or [DEFAULT])
    seen = set()
    for n in names:
        check_name(n)
        if n.lower() in seen:
            raise PlayerError(f'player {n} is named twice')
        seen.add(n.lower())
    return [{'name': n, 'driver': 'bot', 'op': bool(op and i == 0)}
            for i, n in enumerate(names)]


def of(state):
    """The run's players; runs made before players existed have the one client player."""
    if 'players' in state:
        return state['players']
    if state.get('args', {}).get('no_client'):
        return []
    return [{'name': state.get('player') or DEFAULT, 'driver': 'client', 'op': bool(state['args'].get('op'))}]


def find(state, name=None):
    """The player entry for --as NAME (case-insensitive), else the first player."""
    players = of(state)
    if not players:
        raise PlayerError(f'run {state["run_id"]} has no players (it was started with --no-client)')
    if name is None:
        return players[0]
    for p in players:
        if p['name'].lower() == name.lower():
            return p
    raise PlayerError(f'no player {name} in run {state["run_id"]} (players: '
                      f'{", ".join(p["name"] for p in players)}; add one with `mc-ai-e2e player '
                      f'{state["run_id"]} add {name}`)')


def bots(state):
    return [p for p in of(state) if p['driver'] == 'bot']


def client_player(state):
    return next((p for p in of(state) if p['driver'] == 'client'), None)


def socket_path(state):
    return Path(state['run_dir']) / 'players.sock'


def call(state, calls, timeout=None):
    """One request with several calls to the bot host; the list of values, or PlayerError with
    the first failing call's message."""
    sock = socket_path(state)
    if not sock.exists():
        raise PlayerError(f'run {state["run_id"]} has no bot host ({state["state"]})')
    if timeout is None:
        timeout = 30 + sum(float(c.get('timeoutMs') or c.get('waitScreenMs') or c.get('waitMs') or 0)
                           for c in calls) / 1000
    try:
        response = uds.request(sock, {'calls': calls}, timeout=timeout)
    except (uds.ChannelError, ValueError, OSError) as e:
        raise PlayerError(f'bot host: {e}')
    results = response.get('results') or []
    for r in results:
        if not r.get('ok'):
            raise PlayerError(r.get('error') or f'{r.get("op")} failed')
    if len(results) != len(calls):
        raise PlayerError('bot host answered fewer calls than it was sent')
    return [r.get('value') for r in results]
