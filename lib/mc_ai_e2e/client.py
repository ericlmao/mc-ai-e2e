"""High-level client commands (cmd, chat, screen, click, drag, close, inv, hud, hotbar, run).

Each command sends the Groovy file lib/groovy/<name>.groovy, prefixed with `def P = <params>`
and _prelude.groovy, to mc_execute through the run's persistent bridge, in one bridge request.
The script returns a JSON string; the formatting below is pure so the tests can cover it.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from . import common, uds

GROOVY_DIR = common.LIB_DIR / 'groovy'
PRELUDE = GROOVY_DIR / '_prelude.groovy'


class ClientError(Exception):
    """A one-line reason a client command failed."""


def strip(text):
    """Plain text: drop § formatting codes (and a dangling trailing §)."""
    return re.sub('§.?', '', text or '', flags=re.S)


# ---- Groovy plumbing -------------------------------------------------------------------------
def groovy_literal(value):
    """Python value -> Groovy literal (maps, lists, strings, numbers, booleans, None)."""
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int):
        return f'{value}L' if abs(value) > 2**31 - 1 else str(value)
    if isinstance(value, float):
        return f'{value!r}d'
    if isinstance(value, str):
        out = value.replace('\\', '\\\\').replace("'", "\\'").replace('$', '\\$')
        out = out.replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
        return f"'{out}'"
    if isinstance(value, dict):
        if not value:
            return '[:]'
        return '[' + ', '.join(f'{groovy_literal(str(k))}: {groovy_literal(v)}' for k, v in value.items()) + ']'
    if isinstance(value, (list, tuple)):
        return '[' + ', '.join(groovy_literal(v) for v in value) + ']'
    raise TypeError(f'no Groovy literal for {type(value).__name__}')


def parse_param(text):
    """key=value argument value: int, float, true/false/null, else the string itself."""
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return {'true': True, 'false': False, 'null': None}.get(text, text)


def script_path(name):
    p = Path(name)
    if p.suffix != '.groovy':
        p = GROOVY_DIR / f'{name}.groovy'
    elif not p.is_file() and (GROOVY_DIR / p.name).is_file():
        p = GROOVY_DIR / p.name
    if not p.is_file():
        raise ClientError(f'no script {name!r} (looked in {GROOVY_DIR})')
    return p


NEED_PRELUDE = '__mc_ai_e2e_needs_prelude__'


def prelude():
    """(text, version, top-level names) of _prelude.groovy."""
    text = PRELUDE.read_text()
    names = re.findall(r'^def (\w+)', text, re.M)
    return text, hashlib.sha256(text.encode()).hexdigest()[:12], names


def build_code(name, params=None, with_prelude=False):
    """Script code. The prelude is compiled once per client: it stores its closures in the
    persistent binding as `oge`; later scripts only unpack them (saves ~130 ms of compile time per
    call). A script sent without the prelude to a client that lacks this version of it throws
    NEED_PRELUDE, which also stops the bridge request before any later call (a command) runs, and
    run_script resends the whole request with the prelude."""
    text, version, names = prelude()
    head = f'def P = {groovy_literal(params or {})}\n'
    if with_prelude:
        head += text + '\noge = [version: ' + groovy_literal(version) + ', ' + \
            ', '.join(f'{n}: {n}' for n in names) + ']\n'
    else:
        head += (f"if (!binding.hasVariable('oge') || oge?.version != {groovy_literal(version)}) "
                 f"throw new IllegalStateException('{NEED_PRELUDE}')\n" + ''.join(f'def {n} = oge.{n}\n' for n in names))
    return head + script_path(name).read_text()


def decode_typed(node):
    """mc_execute's typed result tree ({"type": "table", "value": ...}) -> plain Python."""
    if not isinstance(node, dict) or 'type' not in node:
        return node
    kind, value = node['type'], node.get('value')
    if kind == 'nil':
        return None
    if kind == 'table':
        if isinstance(value, list):
            return [decode_typed(v) for v in value]
        return {k: decode_typed(v) for k, v in (value or {}).items()}
    return value


def parse_execute_text(text):
    """Split mc_execute text output into (printed lines, returned value). A script that returns
    J(...) yields a JSON string, which is decoded too."""
    i = text.rfind('{\n  "type"')
    if i < 0:
        i = 0 if text.startswith('{"type"') else -1
    if i < 0:
        return text.rstrip('\n'), None
    try:
        value = decode_typed(json.loads(text[i:]))
    except ValueError:
        return text.rstrip('\n'), None
    if isinstance(value, str) and value[:1] in '{[':
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return text[:i].rstrip('\n'), value


def execute_call(name, params=None, timeout_ms=None, with_prelude=False):
    args = {'code': build_code(name, params, with_prelude)}
    if timeout_ms:
        args['timeoutMs'] = int(max(1000, min(300000, timeout_ms)))
    return ('mc_execute', args)


def no_camera(state):
    """Why a run cannot use the camera right now, with the command that gets it."""
    ended = common.read_json(Path(state['run_dir']) / 'camera-ended.json') if state.get('run_dir') else None
    why = (f'the camera lease of {ended["player"]} ended ({ended["reason"]})' if ended
           else 'this run does not have the camera')
    return f'{why}; take it with `mc-ai-e2e camera {state["run_id"]} on [--as NAME]`'


def bridge_socket(state):
    """The camera's bridge socket when this run holds the camera lease (each use counts as
    activity of the lease); ClientError otherwise."""
    from . import camera
    if not camera.holds(state['run_id']):
        raise ClientError(no_camera(state))
    try:
        (Path(state['run_dir']) / 'camera-used').touch()
    except OSError:
        pass
    sock = camera.bridge_path()
    if not sock.exists():
        raise ClientError('the camera has no bridge socket (restarting? `mc-ai-e2e camera status`)')
    return sock


def bridge(state, calls):
    """Send tool calls to the camera's bridge in ONE request; return the list of results (each
    {name, ms, isError, content}). Raises ClientError with a one-line reason."""
    sock = bridge_socket(state)
    request = {'calls': [{'name': n, 'arguments': a} for n, a in calls],
               'out_dir': str(Path(state['run_dir']) / 'tmp' / 'mcp-out')}
    timeout = 30 + sum(a.get('timeoutMs', 10000) for _, a in calls) / 1000
    started = time.monotonic()
    try:
        response = uds.request(sock, request, timeout=timeout)
    except (uds.ChannelError, ValueError) as e:
        raise ClientError(f'bridge: {e}')
    if 'MC_AI_E2E_TIMING' in os.environ:
        print(f'bridge: {len(calls)} call(s) {1000 * (time.monotonic() - started):.0f} ms', file=sys.stderr)
    results = response.get('results', [])
    if not response.get('ok'):
        last = results[-1] if results else {}
        text = ' '.join(c.get('text', '') for c in last.get('content', []) if c.get('type') == 'text')
        reason = response.get('error') or text or 'tool call failed'
        raise ClientError(f'{last.get("name", "bridge")}: {first_line(reason)}')
    return results


def first_line(text):
    """One line of an error: Groovy compile errors keep the line that names the problem."""
    lines = [l.strip() for l in str(text).splitlines() if l.strip()]
    if not lines:
        return ''
    if lines[0].endswith('startup failed:') and len(lines) > 1:
        return f'{lines[0]} {lines[1]}'[:400]
    return lines[0][:400]


def result_text(result):
    return ''.join(c.get('text', '') + '\n' for c in result.get('content', []) if c.get('type') == 'text')


class Script(tuple):
    """A Groovy script call inside a multi-call request: Script((name, params, timeout_ms))."""


def script(name, params=None, timeout_ms=None):
    return Script((name, params, timeout_ms))


def run_script(state, name, params=None, timeout_ms=None, before=(), after=()):
    """Run one Groovy script, optionally between other calls (tool pairs or script(...)) in the
    same bridge request; return (printed text, value) of that script's result."""
    items = [*before, script(name, params, timeout_ms), *after]

    def calls(with_prelude):
        return [execute_call(*i, with_prelude=with_prelude) if isinstance(i, Script) else i for i in items]
    try:
        results = bridge(state, calls(False))
    except ClientError as e:
        if NEED_PRELUDE not in str(e):
            raise
        results = bridge(state, calls(True))  # first use on this client, or a changed prelude
    printed, value = parse_execute_text(result_text(results[len(before)]))
    if isinstance(value, dict) and value.get('error'):
        raise ClientError(value['error'])
    return printed, value


def parse_json_text(v):
    if not isinstance(v, str):
        return v
    try:
        return json.loads(v)
    except ValueError:
        return v


def inflate(value):
    """--json output: component and data-component values travel as JSON strings (keys json,
    *Json, components); parse them in place so the output is one JSON document."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == 'json' or k.endswith('Json') or k == 'components':
                v = [parse_json_text(x) for x in v] if isinstance(v, list) else parse_json_text(v)
            out[k] = inflate(v)
        return out
    if isinstance(value, list):
        return [inflate(v) for v in value]
    return value


# ---- formatting ------------------------------------------------------------------------------
def quote(text):
    return '"' + strip(text).replace('"', '\\"') + '"'


def format_item(item):
    """'minecraft:diamond x5 "Name" | lore 1 | lore 2' (plain text), or 'empty'."""
    if not item:
        return 'empty'
    out = f'{item["id"]} x{item["count"]}'
    if item.get('hidden') or (item.get('name') is not None and not strip(item['name']).strip()):
        out += ' (no name)'  # filler panes: tooltip hidden or a blank custom name
    elif item.get('name') is not None:
        out += ' ' + quote(item['name'])
    if item.get('maxDamage'):
        out += f' dmg {item["damage"]}/{item["maxDamage"]}'
    for line in item.get('lore') or []:
        out += ' | ' + strip(line)
    return out


def format_widget(w):
    parts = [w.get('type', '?')]
    if w.get('text'):
        parts.append(quote(w['text']))
    if 'value' in w and w['value'] is not None:
        parts.append('value=' + quote(str(w['value'])))
    if w.get('active') is False:
        parts.append('inactive')
    if 'x' in w:
        parts.append(f'@{w["x"]},{w["y"]} {w["w"]}x{w["h"]}')
    return ' '.join(parts)


def slot_ranges(indices):
    """[0, 1, 2, 9, 10, 11, 20] -> '0-2,9-11,20'."""
    out, start, prev = [], None, None
    for i in sorted(indices):
        if start is None:
            start = prev = i
        elif i == prev + 1:
            prev = i
        else:
            out.append(f'{start}-{prev}' if prev > start else str(start))
            start = prev = i
    if start is not None:
        out.append(f'{start}-{prev}' if prev > start else str(start))
    return ','.join(out)


def collapse_slots(rows):
    """Rows {idx, item} -> [(slot list text, item line)], one line per distinct item, in the order
    of each item's first slot; empty slots (item None) stay one per line."""
    groups, order = {}, []
    for row in rows:
        line = format_item(row['item'])
        key = line if row['item'] else ('empty', row['idx'])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row['idx'])
    return [(slot_ranges(groups[k]), 'empty' if isinstance(k, tuple) else k) for k in order]


def format_screen(info, collapse=False):
    """Container listing; collapse=True merges slots holding an identical item into one line."""
    if not info or not info.get('open'):
        return 'no screen open'
    lines = [f'{info.get("menuType") or info["cls"]} {quote(info.get("title") or "")}']
    if info.get('container'):
        lines[0] += f' size={info["size"]} id={info["containerId"]}'
        rows = info.get('slots', [])
        menu = [r for r in rows if r['menu']]
        own = [r for r in rows if not r['menu']]
        n = info['size']
        own_header = (f'-- player inventory (from slot {n}: inv:0-26 = {n}-{n + 26}, '
                      f'hotbar:1-9 = {n + 27}-{n + 35})')
        for part, header in ((menu, None), (own, own_header)):
            if header:
                lines.append(header)
            if collapse:
                lines += [f'{slots} {line}' for slots, line in collapse_slots(part)]
            else:
                lines += [f'{r["idx"]}{alias_suffix(r["idx"], n, r["menu"])} {format_item(r["item"])}' for r in part]
        if collapse:
            used = sum(1 for r in menu if r['item'])
            lines[0] += f' | Slots used: {used}/{info["size"]}'
        lines.append(f'cursor: {format_item(info.get("cursor"))}')
        for w in info.get('widgets') or []:
            lines.append('widget: ' + format_widget(w))
    else:
        lines[0] = f'{info["cls"]} {quote(info.get("title") or "")}'
        lines += [f'body: {quote(b)}' for b in info.get('body') or []]
        if info.get('lines') is not None:
            for i, text in enumerate(info['lines']):
                lines.append(f'line {i}{"*" if info.get("line") == i else ""}: {quote(text)}')
        for w in info.get('widgets') or []:
            lines.append(format_widget(w))
    return '\n'.join(lines)


# ---- slot aliases: hotbar:1-9, inv:0-26, offhand -------------------------------------------
SLOT_ALIAS = re.compile(r'(hotbar):([1-9])|(inv):(\d+)|(offhand)')


def alias_suffix(idx, menu_size=None, in_menu=False):
    alias = None if in_menu else slot_alias(idx, menu_size)
    return f' ({alias})' if alias else ''


def slot_alias(idx, menu_size=None):
    """The alias of a player-inventory slot index: in an open menu of menu_size slots its player
    part follows the menu (inv:0 = menu_size); without a menu the inventory's own numbering
    (0-8 hotbar, 9-35 inv, 40 offhand). None for any other slot."""
    if menu_size is not None:
        k = idx - menu_size
        return f'inv:{k}' if 0 <= k <= 26 else f'hotbar:{k - 26}' if 27 <= k <= 35 else None
    return (f'hotbar:{idx + 1}' if 0 <= idx <= 8 else f'inv:{idx - 9}' if 9 <= idx <= 35
            else 'offhand' if idx == 40 else None)


def resolve_slot(text, screen):
    """A slot argument -> its index: a number as given, or hotbar:N, inv:N or offhand resolved
    against the open menu (`screen`, a driver screen() result). Raises ValueError."""
    text = str(text).strip()
    if re.fullmatch(r'-?\d+', text):
        return int(text)
    m = SLOT_ALIAS.fullmatch(text)
    if not m or (m.group(3) and not 0 <= int(m.group(4)) <= 26):
        raise ValueError(f'bad slot {text!r} (a number, hotbar:1-9, inv:0-26 or offhand)')
    size = screen.get('size') if screen and screen.get('open') and screen.get('container') else None
    if m.group(5):
        if size is not None:
            raise ValueError('the offhand has no slot in an open menu (click --offhand swaps with it, '
                             '`item offhand` reads it)')
        return 40
    k = int(m.group(2)) - 1 + 27 if m.group(1) else int(m.group(4))
    return (size + k) if size is not None else (k - 27 if m.group(1) else k + 9)


def needs_screen(texts):
    """Whether any slot argument is an alias (resolving it needs the open screen)."""
    return any(SLOT_ALIAS.fullmatch(str(t).strip()) for t in texts)


# ---- clicks ----------------------------------------------------------------------------------
OUTSIDE = -999


def click_spec(slot, right=False, middle=False, shift=False, double=False, drop=False,
               drop_stack=False, hotbar=None, offhand=False, outside=False):
    """Flags -> (slot, button, ClickType name), as AbstractContainerScreen sends them."""
    modes = [n for n, on in (('--middle', middle), ('--shift', shift), ('--double', double),
                             ('--drop', drop), ('--drop-stack', drop_stack),
                             ('--hotbar', hotbar is not None), ('--offhand', offhand)) if on]
    if len(modes) > 1:
        raise ClientError(f'pick one of {" ".join(modes)}')
    if right and modes and modes[0] not in ('--shift',):
        raise ClientError(f'--right does not combine with {modes[0]}')
    if outside:
        if modes:
            raise ClientError(f'--outside does not combine with {modes[0]}')
        return OUTSIDE, 1 if right else 0, 'PICKUP'
    if slot is None or slot < 0:
        raise ClientError('a slot index >= 0 is needed (or --outside)')
    if hotbar is not None:
        if not 1 <= hotbar <= 9:
            raise ClientError('--hotbar takes 1-9')
        return slot, hotbar - 1, 'SWAP'
    if offhand:
        return slot, 40, 'SWAP'
    if middle:
        return slot, 2, 'CLONE'
    if shift:
        return slot, 1 if right else 0, 'QUICK_MOVE'
    if double:
        return slot, 0, 'PICKUP_ALL'
    if drop or drop_stack:
        return slot, 1 if drop_stack else 0, 'THROW'
    return slot, 1 if right else 0, 'PICKUP'


def quickcraft_mask(stage, kind):
    """AbstractContainerMenu.getQuickcraftMask: stage 0 start, 1 add, 2 end; kind 0 left, 1 right."""
    return (stage & 3) | (kind & 3) << 2


def drag_clicks(slots, right=False):
    kind = 1 if right else 0
    if not slots:
        raise ClientError('drag needs at least one slot')
    return ([(OUTSIDE, quickcraft_mask(0, kind))] + [(s, quickcraft_mask(1, kind)) for s in slots] +
            [(OUTSIDE, quickcraft_mask(2, kind))])


def screen_key(info):
    if not info or not info.get('open'):
        return None
    return (info.get('cls'), info.get('title'), info.get('containerId'))


def format_changes(before, after):
    """Change summary of a click: changed slots before -> after, the cursor, and the screen."""
    lines = []
    if screen_key(before) != screen_key(after):
        if not after or not after.get('open'):
            return 'screen closed'
        lines.append(f'screen: {quote(after.get("title") or "")} ({after.get("menuType") or after["cls"]})')
        if after.get('container'):
            lines.append(f'cursor: {format_item(after.get("cursor"))}')
        return '\n'.join(lines)
    old = {r['idx']: r['item'] for r in before.get('slots', [])}
    new = {r['idx']: r['item'] for r in after.get('slots', [])}
    for idx in sorted(set(old) | set(new)):
        if old.get(idx) != new.get(idx):
            lines.append(f'{idx}: {format_item(old.get(idx))} -> {format_item(new.get(idx))}')
    if not lines:
        lines.append('no slot changed')
    lines.append(f'cursor: {format_item(after.get("cursor"))}')
    if before.get('title') != after.get('title'):
        lines.append(f'screen: {quote(after.get("title") or "")}')
    return '\n'.join(lines)


# ---- chat ------------------------------------------------------------------------------------
def messages_since(messages, mark):
    """Messages (newest first, each {plain, addedTime}) newer than mark {addedTime, plain};
    returns (messages oldest first, whether the mark was found)."""
    if not mark:
        return list(reversed(messages)), True
    out = []
    for m in messages:
        # a bot's mark is its chat sequence number alone ({addedTime}), a client's has the text too
        if m.get('addedTime') == mark.get('addedTime') and ('plain' not in mark or m.get('plain') == mark.get('plain')):
            return list(reversed(out)), True
        if m.get('addedTime', 0) < mark.get('addedTime', 0):
            return list(reversed(out)), True
        out.append(m)
    return list(reversed(out)), False


def chat_mark(messages):
    return {'addedTime': messages[0].get('addedTime'), 'plain': messages[0].get('plain')} if messages else \
        {'addedTime': -1, 'plain': None}


# ---- hud and inventory -----------------------------------------------------------------------
def format_hud(h):
    lines = []
    p = h.get('player', {})
    lines.append(f'pos {p.get("x"):.2f} {p.get("y"):.2f} {p.get("z"):.2f} yaw {p.get("yaw"):.0f} '
                 f'pitch {p.get("pitch"):.0f} {p.get("dimension")} {p.get("gameMode")}')
    lines.append(f'health {p.get("health"):g}/{p.get("maxHealth"):g} food {p.get("food")} '
                 f'level {p.get("level")} ({p.get("xpProgress", 0):.0%})')
    if h.get('actionbar') is not None:
        lines.append(f'actionbar: {quote(h["actionbar"])}' + ('' if h.get('actionbarVisible') else ' (faded)'))
    if h.get('title') is not None or h.get('subtitle') is not None:
        lines.append(f'title: {quote(h.get("title") or "")} subtitle: {quote(h.get("subtitle") or "")}'
                     + ('' if h.get('titleVisible') else ' (faded)'))
    for b in h.get('bossbars', []):
        lines.append(f'bossbar: {quote(b["name"])} {b["progress"]:.0%} {b["color"]} {b["overlay"]}')
    sb = h.get('sidebar')
    if sb:
        lines.append(f'sidebar: {quote(sb["title"])}')
        lines += [f'  {quote(r["text"])} {r["score"]}' for r in sb['lines']]
    tab = h.get('tab', {})
    if tab.get('header'):
        lines.append(f'tab header: {quote(tab["header"])}')
    if tab.get('footer'):
        lines.append(f'tab footer: {quote(tab["footer"])}')
    for e in tab.get('players', []):
        lines.append(f'tab: {quote(e["display"])} ({e["name"]}, {e["gameMode"]}, {e["latency"]} ms)')
    return '\n'.join(l.replace('\n', '\\n') for l in lines)


def component_text(value):
    """A data component's value as `item` prints it: compact JSON with sorted keys (the codec's
    JsonOps form, the same from either driver)."""
    if isinstance(value, str) and value.startswith('<not serialisable'):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def format_item_detail(v, defaults=False):
    """`mc-ai-e2e item`: where, id x count, name, lore lines, then `key = value` per component."""
    item = v.get('item')
    if not item:
        return f'{v.get("where")}: empty'
    lines = [f'{v.get("where")}: {item["id"]} x{item["count"]}']
    if item.get('name') is not None:
        lines.append(f'name: {quote(item["name"])}')
    if item.get('lore'):
        lines.append('lore: ' + ' | '.join(quote(line) for line in item['lore']))
    for key, value in sorted((v.get('components') or {}).items()):
        lines.append(f'{key} = {"absent" if value is None else component_text(value)}')
    for key in v.get('removed') or []:
        lines.append(f'!{key} (removed from the defaults)')
    if not defaults:
        lines.append("(the item type's default components are not shown; --defaults, with a real client)")
    return '\n'.join(lines)


def format_inventory(inv):
    lines = [f'selected hotbar {inv["selected"] + 1} (slot {inv["selected"]})',
             f'held: {format_item(inv.get("held"))}',
             f'offhand: {format_item(inv.get("offhand"))}']
    for slot in ('head', 'chest', 'legs', 'feet'):
        if inv['armor'].get(slot):
            lines.append(f'{slot}: {format_item(inv["armor"][slot])}')
    for row in inv.get('items', []):
        lines.append(f'{row["idx"]}{alias_suffix(row["idx"])} {format_item(row["item"])}')
    return '\n'.join(lines)
