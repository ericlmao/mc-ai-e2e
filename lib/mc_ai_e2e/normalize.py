"""One canonical form for what both player drivers return (see drivers.py).

The real client encodes text components and item components with Mojang's codecs (JsonOps); the
bot host gets the same data off the wire as NBT and protocol structures. The bot host already
names registry references and turns NBT into plain values (lib/players/convert.mjs); this module
does the rest for both drivers alike, so one renderer prints the same text whichever driver
served a command:

- text components: {"": x} unwrapped (NBT lists of mixed types), style flags as booleans (NBT
  bytes), a component that is only text collapsed to its string, the redundant "type" key dropped;
- items: their name, lore and text-valued data components as canonical text;
- screens: no client class name or state id on a container screen (the bot has neither);
- angles: Minecraft's convention in degrees, yaw in [-180, 180); the bot host reports
  mineflayer's (yaw = pi - Minecraft yaw, pitch = -Minecraft pitch, radians).
"""
import math

STYLE_FLAGS = ('bold', 'italic', 'underlined', 'strikethrough', 'obfuscated')
TEXT_TYPES = ('text', 'translatable', 'score', 'selector', 'keybind', 'nbt', 'object')
TEXT_COMPONENTS = ('minecraft:custom_name', 'minecraft:item_name')


def text(v):
    """A text component (JSON from the client's codec, or simplified NBT) in canonical form."""
    if isinstance(v, list):
        return [text(x) for x in v]
    if not isinstance(v, dict):
        return v
    if set(v) == {''}:
        return text(v[''])
    out = {}
    for key, value in v.items():
        if key in STYLE_FLAGS and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = bool(value)
        elif key in ('extra', 'with') and isinstance(value, list):
            value = [text(x) for x in value]
        elif key == 'separator':
            value = text(value)
        elif key == 'type' and value in TEXT_TYPES:
            continue
        out[key] = value
    if list(out) == ['text']:
        return out['text']
    return dict(sorted(out.items()))


def wrap_yaw(degrees):
    """Degrees -> [-180, 180)."""
    return (degrees + 180.0) % 360.0 - 180.0


def bot_angles(yaw_rad, pitch_rad):
    """mineflayer's yaw and pitch (radians) -> Minecraft's (degrees)."""
    return wrap_yaw(math.degrees(math.pi - yaw_rad)), 0.0 - math.degrees(pitch_rad) + 0.0


def _rich(v):
    """--json form {text, json}: canonical json; anything else unchanged."""
    if isinstance(v, dict) and 'json' in v:
        return {**v, 'json': text(v['json'])}
    return v


def component_value(key, value):
    if key.lstrip('!') in TEXT_COMPONENTS:
        return text(value)
    if key == 'minecraft:lore' and isinstance(value, list):
        return [text(x) for x in value]
    if key in ('minecraft:bundle_contents', 'minecraft:charged_projectiles') and isinstance(value, list):
        return [stack(x) for x in value]
    if key == 'minecraft:container' and isinstance(value, list):
        return [{**e, 'item': stack(e.get('item'))} if isinstance(e, dict) else e for e in value]
    return value


def components(patch):
    if not isinstance(patch, dict):
        return patch
    return {k: component_value(k, v) for k, v in sorted(patch.items())}


def stack(s):
    """A nested item stack as the ItemStack codec writes it: {id, count, components?}."""
    if not isinstance(s, dict):
        return s
    return {**s, **({'components': components(s['components'])} if 'components' in s else {})}


def item(it):
    """An itemInfo record (id, count, name, lore, ...; with --json also nameJson, loreJson and
    the component patch)."""
    if not it:
        return it
    out = dict(it)
    if 'nameJson' in out:
        out['nameJson'] = text(out['nameJson'])
    if out.get('loreJson'):
        out['loreJson'] = [text(x) for x in out['loreJson']]
    else:  # every item type has an empty lore by default, which only the client reads
        out.pop('loreJson', None)
    if 'components' in out:
        out['components'] = components(out['components'])
    return out


def rows(slot_rows):
    return [{**r, 'item': item(r.get('item'))} for r in slot_rows or []]


def screen(s):
    if not s or not s.get('open'):
        return {'open': False}
    out = dict(s)
    out.pop('stateId', None)
    if out.get('container'):
        out.pop('cls', None)
        out['slots'] = rows(out.get('slots'))
        out['cursor'] = item(out.get('cursor'))
    if 'titleJson' in out:
        out['titleJson'] = text(out['titleJson'])
    return out


def screen_key(s):
    """The short screen record of cmd and close: {menuType, title, containerId} for a container,
    {cls, title} for any other screen (the real client only)."""
    if not s or s.get('closed'):
        return s
    if s.get('menuType'):
        return {'menuType': s['menuType'], 'title': s.get('title'), 'containerId': s.get('containerId')}
    return {k: s[k] for k in ('cls', 'title') if k in s}


def click(v):
    return {**v, 'before': screen(v.get('before')), 'after': screen(v.get('after'))}


def inventory(v):
    return {**v, 'held': item(v.get('held')), 'offhand': item(v.get('offhand')),
            'armor': {k: item(x) for k, x in (v.get('armor') or {}).items()}, 'items': rows(v.get('items'))}


def item_detail(v):
    out = dict(v)
    out['item'] = item(v.get('item'))
    if 'components' in out:
        out['components'] = components(out['components'])
    out.pop('defaultsHidden', None)
    return out


def hud(h):
    out = {k: _rich(v) for k, v in h.items()}
    out['bossbars'] = [{**b, 'name': _rich(b.get('name'))} for b in h.get('bossbars') or []]
    if h.get('sidebar'):
        sb = h['sidebar']
        out['sidebar'] = {'title': _rich(sb.get('title')),
                          'lines': [{**r, 'text': _rich(r.get('text'))} for r in sb.get('lines') or []]}
    tab = h.get('tab') or {}
    out['tab'] = {'header': _rich(tab.get('header')), 'footer': _rich(tab.get('footer')),
                  'players': [{**p, 'display': _rich(p.get('display'))} for p in tab.get('players') or []]}
    p = dict(h.get('player') or {})
    if 'yawRad' in p:
        p['yaw'], p['pitch'] = bot_angles(p.pop('yawRad'), p.pop('pitchRad'))
    elif 'yaw' in p:
        p['yaw'] = wrap_yaw(float(p['yaw']))
        p['pitch'] = float(p['pitch'])
    for key in ('health', 'maxHealth', 'xpProgress'):
        if key in p and p[key] is not None:
            p[key] = float(p[key])
    out['player'] = p
    return out


def chat_messages(messages):
    return [{**m, 'json': text(m['json'])} if 'json' in m else m for m in messages or []]


def cmd_result(v):
    out = dict(v)
    out['lines'] = [{**l, 'json': text(l.get('json'))} if isinstance(l, dict) else l for l in v.get('lines') or []]
    out['screen'] = screen_key(v.get('screen'))
    return out
