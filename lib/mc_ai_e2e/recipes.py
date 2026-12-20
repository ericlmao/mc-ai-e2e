"""`mc-ai-e2e run` on a bot: the recipes the bot host performs (lib/players/bot-host.mjs RECIPES),
their arguments, and their one-line results. Names and arguments follow the client's Groovy
recipes (lib/groovy/) wherever they mean the same; what only a rendering client can do says so."""
import json

FACES = ('down', 'up', 'north', 'south', 'west', 'east')
INT, NUM, BOOL, STR = 'int', 'number', 'bool', 'text'
XYZ = {'x': INT, 'y': INT, 'z': INT}

# name -> (argument types, required groups: each a tuple of keys that must all be given; one of
# the groups must be complete when there are several)
SPECS = {
    'look': ({**XYZ, 'entity': INT, 'use': BOOL, 'attack': BOOL}, [('x', 'y', 'z'), ('entity',)]),
    'use': ({'hand': ('main', 'off'), 'hold': INT}, []),
    'break': ({**XYZ, 'face': FACES, 'timeoutMs': INT}, [('x', 'y', 'z')]),
    'place': ({**XYZ, 'face': FACES}, [('x', 'y', 'z')]),
    'walk': ({'blocks': NUM, 'x': NUM, 'z': NUM, 'key': ('up', 'down', 'left', 'right'), 'sprint': BOOL,
              'jump': BOOL, 'sneak': BOOL, 'timeoutMs': INT}, [('blocks',), ('x', 'z')]),
    'jump': ({}, []),
    'sneak': ({'on': BOOL}, []),
    'sprint': ({'on': BOOL}, []),
    'offhand': ({}, []),
    'drop': ({'stack': BOOL}, []),
    'pickup': ({'entity': INT, 'range': NUM, 'timeoutMs': INT}, []),
    'sign': ({**XYZ, 'line1': STR, 'line2': STR, 'line3': STR, 'line4': STR, 'back': BOOL}, [(), ('x', 'y', 'z')]),
    'anvil': ({'name': STR}, [('name',)]),
    'type': ({'text': STR, 'clear': BOOL, 'enter': BOOL}, [('text',)]),
    'book': ({'slot': INT, 'hand': ('main', 'off')}, []),
    'dialog': ({}, []),
    'button': ({'label': STR, 'index': INT}, [('label',)]),
    'pack': ({'accept': BOOL, 'auto': ('accept', 'decline', 'ask'), 'again': BOOL}, []),
    'key': ({'name': STR, 'hold': INT}, [('name',)]),
    'wait': ({'chat': STR, 'screen': STR, 'title': STR, 'actionbar': STR, 'hudtitle': STR, 'entity': STR,
              'name': STR, 'range': NUM, 'absent': BOOL, 'block': STR, 'is': STR, 'slot': STR, 'item': STR,
              'count': INT, 'timeoutMs': INT}, []),
}
OPEN_KEYS = {'button': 'in_'}   # button in_<key>=value fills dialog input <key>

NEEDS_CLIENT = {
    'hover': 'a tooltip is rendered only by the real client',
    'click': 'use `mc-ai-e2e click` (slot clicks); `run click` drives the real client\'s mouse',
    'close': 'use `mc-ai-e2e close`',
    'screen': 'use `mc-ai-e2e screen`',
    'hud': 'use `mc-ai-e2e hud`',
    'inv': 'use `mc-ai-e2e inv`',
    'item': 'use `mc-ai-e2e item`',
    'hotbar': 'use `mc-ai-e2e hotbar`',
    'cmd': 'use `mc-ai-e2e cmd`',
    'leave': 'use `mc-ai-e2e rejoin`',
}
# key name=<x> on a bot: the keys whose effect a bot reproduces, as (recipe, args)
BOT_KEYS = {'swapOffhand': ('offhand', {}), 'drop': ('drop', {}), 'jump': ('jump', {}),
            'shift': ('sneak', {}), 'sprint': ('sprint', {}),
            'up': ('hold', {}), 'down': ('hold', {}), 'left': ('hold', {}), 'right': ('hold', {})}
CLIENT_MSG = ('`run {name}` on a bot: {why}; it needs the real client (`mc-ai-e2e camera <run> on`, '
              'or one picture with `mc-ai-e2e shot <run> <name> --do ...`).')


class RecipeError(Exception):
    pass


def client_only(name):
    """The one-line reason a recipe needs the real client, or None when a bot can run it."""
    if name.endswith('.groovy') or '/' in name:
        return CLIENT_MSG.format(name=name, why='a Groovy script runs inside the real client')
    if name in NEEDS_CLIENT:
        return CLIENT_MSG.format(name=name, why=NEEDS_CLIENT[name])
    if name not in SPECS:
        known = ', '.join(sorted(SPECS))
        raise RecipeError(f'run: no recipe {name!r} for a bot (bot recipes: {known})')
    return None


def check_type(recipe, key, kind, value):
    if isinstance(kind, tuple):
        if value not in kind:
            raise RecipeError(f'{recipe}: {key} must be one of {", ".join(kind)}, not {value!r}')
        return value
    if kind == INT and not (isinstance(value, int) and not isinstance(value, bool)):
        raise RecipeError(f'{recipe}: {key} must be a whole number, not {value!r}')
    if kind == NUM and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise RecipeError(f'{recipe}: {key} must be a number, not {value!r}')
    if kind == BOOL and not isinstance(value, bool):
        raise RecipeError(f'{recipe}: {key} must be true or false, not {value!r}')
    if kind == STR:
        if value is None:
            raise RecipeError(f'{recipe}: {key} needs a value')
        return value if isinstance(value, str) else json.dumps(value) if not isinstance(value, (int, float)) else (
            str(value).lower() if isinstance(value, bool) else str(value))
    return value


def validate(name, params):
    """Check a bot recipe's key=value arguments; return the arguments the bot host gets."""
    types, groups = SPECS[name]
    out, extra = {}, {}
    prefix = OPEN_KEYS.get(name)
    for key, value in params.items():
        if prefix and key.startswith(prefix) and len(key) > len(prefix):
            extra[key[len(prefix):]] = value if isinstance(value, str) else json.dumps(value)
            continue
        if key not in types:
            allowed = ', '.join(types) or 'none'
            raise RecipeError(f'{name}: unknown argument {key!r} (takes: {allowed})')
        out[key] = check_type(name, key, types[key], value)
    if groups and not any(all(k in out for k in g) for g in groups):
        want = ' or '.join(' '.join(f'{k}=' for k in g) or 'nothing' for g in groups)
        raise RecipeError(f'{name}: needs {want}')
    if name == 'look' and 'entity' in out and any(k in out for k in 'xyz'):
        raise RecipeError('look: give x= y= z= or entity=, not both')
    if name == 'look' and out.get('use') and out.get('attack'):
        raise RecipeError('look: use=true or attack=true, not both')
    if name == 'walk' and 'blocks' in out and ('x' in out or 'z' in out):
        raise RecipeError('walk: give blocks= or x= z=, not both')
    if name == 'sign' and any(k in out for k in 'xyz') and not all(k in out for k in 'xyz'):
        raise RecipeError('sign: give all of x= y= z= or none (the editor that is open)')
    if extra:
        out['inputs'] = extra
    if name == 'wait':
        out = {'conditions': parse_wait(out), **({'timeoutMs': out['timeoutMs']} if 'timeoutMs' in out else {})}
    return out


def parse_coords(text):
    parts = text.replace(',', ' ').split()
    if len(parts) != 3:
        raise ValueError
    return [int(p) for p in parts]


def parse_wait(a):
    """wait's arguments -> the condition object of the bot host's checkConditions (world.mjs).
    chat/actionbar/hudtitle/screen are regular expressions (screen also open|closed), title the
    exact screen title (as the client's wait), entity a type id (with name=, range=, absent=),
    block='x,y,z' with is='id[prop=value,...]', slot=held|offhand|cursor|N with item=id|empty."""
    c = {}
    for key in ('chat', 'screen', 'title', 'actionbar'):
        if key in a:
            c[key] = a[key]
    if 'hudtitle' in a:
        c['hudTitle'] = a['hudtitle']
    if 'entity' in a or 'absent' in a or 'name' in a:
        if 'entity' not in a and 'name' not in a:
            raise RecipeError('wait: absent=true needs entity= or name=')
        e = {'type': ns(a['entity']) if 'entity' in a else None}
        if 'name' in a:
            e['name'] = a['name']
        if 'range' in a:
            e['range'] = a['range']
        if a.get('absent'):
            e['absent'] = True
        c['entity'] = e
    elif 'range' in a:
        raise RecipeError('wait: range= goes with entity=')
    if 'block' in a or 'is' in a:
        if 'block' not in a or 'is' not in a:
            raise RecipeError("wait: block='x,y,z' and is=<block id[state]> go together")
        try:
            x, y, z = parse_coords(a['block'])
        except ValueError:
            raise RecipeError(f"wait: block must be 'x,y,z', not {a['block']!r}") from None
        c['block'] = {'x': x, 'y': y, 'z': z, 'is': a['is']}
    if 'slot' in a or 'item' in a or 'count' in a:
        if 'slot' not in a or 'item' not in a:
            raise RecipeError('wait: slot= (held, offhand, cursor or a number) and item= (an id or empty) go together')
        where = a['slot']
        if where not in ('held', 'offhand', 'cursor') and not where.lstrip('-').isdigit():
            raise RecipeError(f'wait: slot must be held, offhand, cursor or a slot number, not {where!r}')
        c['slot'] = {'where': where if not where.lstrip('-').isdigit() else int(where),
                     'item': a['item'] if a['item'] == 'empty' else ns(a['item'])}
        if 'count' in a:
            c['slot']['count'] = a['count']
    if not c:
        raise RecipeError('wait: give at least one condition (chat=, screen=, title=, actionbar=, hudtitle=, '
                          "entity=, block='x,y,z' is=, slot= item=)")
    return c


def ns(i):
    return i if ':' in i else f'minecraft:{i}'


def translate(name, args):
    """`key name=<x>` -> the bot recipe that has the same effect, or RecipeError."""
    if name != 'key':
        return name, args
    key = args['name']
    if key not in BOT_KEYS:
        raise RecipeError(CLIENT_MSG.format(name=f'key name={key}', why='a bot has no key bindings beyond '
                                            + ', '.join(BOT_KEYS)))
    recipe, extra = BOT_KEYS[key]
    hold = args.get('hold')
    if recipe == 'hold' or (hold and key in ('jump', 'shift', 'sprint')):
        if not hold:
            raise RecipeError(f'key name={key}: a movement key needs hold=<ms> on a bot')
        control = {'up': 'forward', 'down': 'back', 'shift': 'sneak'}.get(key, key)
        return 'hold', {'control': control, 'ms': hold}
    return recipe, extra


# ---- one-line results ------------------------------------------------------------------------
def fmt_item(i):
    if not i:
        return 'empty'
    return f'{i["id"]} x{i["count"]}' + (f' "{i["name"]}"' if i.get('name') else '')


def fmt_pos(p):
    return ' '.join(f'{v:g}' for v in p)


def fmt_hit(v):
    angles = f'yaw {v["yaw"]:g} pitch {v["pitch"]:g}'
    if v.get('type') == 'BLOCK':
        return f'block {v["block"]} at {fmt_pos(v["pos"])} face {v.get("face")} ({v["distance"]:g} m), {angles}'
    if v.get('type') == 'ENTITY':
        name = f' "{v["name"]}"' if v.get('name') else ''
        return f'entity {v["entity"]} {v["entityType"]}{name} ({v["distance"]:g} m), {angles}'
    return f'nothing in reach, {angles}'


def fmt_effects(v):
    out = []
    if v.get('screen'):
        s = v['screen']
        out.append(f'screen "{s.get("title") or ""}" ({s.get("menuType")})')
    if v.get('dialog') is not None:
        out.append(f'dialog "{v["dialog"]}"')
    if v.get('signEditor'):
        out.append(f'sign editor {fmt_pos(v["signEditor"])}')
    if v.get('book'):
        out.append('book opened')
    return ', '.join(out)


def fmt_conditions(v):
    return ', '.join(f'{k}={json.dumps(x, ensure_ascii=False)}' for k, x in v.items())


def format_result(name, v):
    """The one line `run <name>` prints for a bot."""
    if name == 'look':
        line = fmt_hit(v)
        if v.get('attacked'):
            hp = '' if v.get('health') is None else f', health {v.get("healthBefore")} -> {v["health"]}'
            line += f'; attacked{hp}{"" if v.get("alive") else ", it died"}'
        if v.get('used'):
            line += '; used -> ' + (fmt_effects(v) or 'no screen')
        return line
    if name == 'use':
        return f'used {fmt_item(v["used"])} ({v["hand"]} hand) -> ' + (fmt_effects(v) or 'no screen') + f'; now {fmt_item(v.get("after"))}'
    if name == 'break':
        return f'broke {v["block"]} in {v["ms"]} ms (expected {v["expectedMs"]} ms); now {v["now"]}'
    if name == 'place':
        return f'placed {v["block"]} at {fmt_pos(v["pos"])} against {v["against"]} {v["face"]}' + (
            f'; {fmt_effects(v)}' if fmt_effects(v) else '')
    if name == 'walk':
        return f'moved {v["moved"]:g} blocks in {v["ms"]} ms, now at {fmt_pos(v["pos"])}'
    if name == 'hold':
        return f'held {v["control"]} {v["ms"]} ms, moved {v["moved"]:g}, now at {fmt_pos(v["pos"])}'
    if name == 'jump':
        return f'{"jumped" if v["jumped"] else "did not leave the ground"} (rose {v["rise"]:g}), now at {fmt_pos(v["pos"])}'
    if name in ('sneak', 'sprint'):
        return f'{name} {"on" if v[name] else "off"}'
    if name == 'offhand':
        return f'swapped: held {fmt_item(v["held"])}, offhand {fmt_item(v["offhand"])}'
    if name == 'drop':
        return f'dropped {"the stack of " if v["stack"] else "one "}{v["dropped"]}; held now {fmt_item(v["held"])}'
    if name == 'pickup':
        return f'picked up {fmt_item(v.get("item"))} (entity {v["entity"]}) in {v["ms"]} ms' + (
            '' if v.get('byMe') else ' (gone; the collect packet was not seen)')
    if name == 'sign':
        shown = (v.get('sign') or {}).get(v['side']) if v.get('sign') else None
        return f'sign {fmt_pos(v["pos"])} {v["side"]}: ' + ' | '.join(shown if shown else v['sent']) + (
            '' if shown else ' (sent; the server sent no text back yet)')
    if name in ('anvil', 'type'):
        return f'anvil name "{v["name"]}": input {fmt_item(v.get("input"))}, result {fmt_item(v.get("result"))}'
    if name == 'book':
        pages = ' | '.join(f'{i + 1}: {p}' for i, p in enumerate(v.get('pages') or []))
        head = f'"{v["title"]}" by {v["author"]}, ' if v.get('title') else ''
        return f'{v["item"]} {head}{len(v.get("pages") or [])} page(s): {pages}'
    if name == 'dialog':
        buttons = ', '.join(f'"{b["label"]}"' + (f' ({b["action"]})' if b.get('action') else '') for b in v['buttons'])
        body = ' / '.join(v['body'])
        return f'dialog {v["type"]} "{v["title"]}": {body or "(no body)"}; buttons: {buttons or "none"}'
    if name == 'button':
        lines = f'; chat: {" / ".join(v["lines"])}' if v.get('lines') else ''
        return f'pressed "{v["pressed"]}": sent {v["sent"]}{lines}' + ('' if v.get('dialog') is None else f'; dialog "{v["dialog"]["title"]}" open')
    if name == 'pack':
        return (f'resource pack {v["url"]} (hash {v.get("hash") or "-"}): {v.get("answer") or "not answered"}; ' if v.get('url') else 'no resource pack request yet; ') + f'future requests: {v["auto"]}'
    if name == 'wait':
        return f'ok after {v["ms"]} ms' + (f' (screen "{v["screen"]}")' if v.get('screen') else '')
    return json.dumps(v, ensure_ascii=False)

