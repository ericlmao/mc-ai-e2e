"""What `expect` waits for beyond chat and screens, and the menu-item selector it shares with
`click`: pure functions over the canonical data both drivers return (normalize.py), so a bot and
the camera agree on every condition."""
import argparse
import math
import re

from . import client

ITEM_ID = re.compile(r'(?:[a-z0-9_.-]+:)?[a-z0-9_./-]+')
DEFAULT_TIMEOUT = 5.0  # seconds expect and click by item wait
SHOWN = 3          # menu items a timeout message lists
SHOWN_CHARS = 80   # and how much of each


# ---- argument parsing (argparse types raise ArgumentTypeError: usage, exit 2) -----------------
def seconds(text):
    """A finite, non-negative number of seconds."""
    v = _number(text)
    if v < 0:
        raise argparse.ArgumentTypeError(f'want seconds >= 0, not {text!r}')
    return v


def tolerance(text):
    """A finite, non-negative distance in blocks."""
    v = _number(text)
    if v < 0:
        raise argparse.ArgumentTypeError(f'want a distance >= 0, not {text!r}')
    return v


def coordinate(text):
    return _number(text)


def _number(text):
    try:
        v = float(text)
    except ValueError:
        v = math.nan
    if not math.isfinite(v):
        raise argparse.ArgumentTypeError(f'want a finite number, not {text!r}')
    return v


def item_id(text):
    """An item's registry id; a bare path means minecraft:. Raises ValueError."""
    t = (text or '').strip()
    if not ITEM_ID.fullmatch(t):
        raise ValueError(f'bad item id {text!r} (a registry id such as diamond or mypack:coin)')
    return t if ':' in t else f'minecraft:{t}'


def regex(flag, text):
    """Compile a user's regex; ValueError naming the flag."""
    try:
        return re.compile(text)
    except re.error as e:
        raise ValueError(f'{flag} {text!r}: {e}')


def short(text, limit=SHOWN_CHARS):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + '…'


# ---- inventory ---------------------------------------------------------------------------------
def inventory_count(inv, wanted):
    """(total, slot labels) of item `wanted` in the player inventory (slots 0-35) and the offhand.
    The held item is one of slots 0-8 and is not counted again; armour is not counted."""
    total, where = 0, []
    for row in inv.get('items') or []:
        it = row.get('item')
        if it and it.get('id') == wanted:
            total += int(it.get('count') or 0)
            where.append(str(row['idx']))
    off = inv.get('offhand')
    if off and off.get('id') == wanted:
        total += int(off.get('count') or 0)
        where.append('offhand')
    return total, where


# ---- position ----------------------------------------------------------------------------------
def near(pos, target, tol):
    """Whether pos {x, y, z} lies within tol blocks of target (x, y or None, z) on every axis."""
    if not pos or any(pos.get(k) is None for k in 'xyz'):
        return False
    x, y, z = target
    return (abs(pos['x'] - x) <= tol and abs(pos['z'] - z) <= tol
            and (y is None or abs(pos['y'] - y) <= tol))


def format_target(target):
    x, y, z = target
    return ' '.join(f'{v:g}' for v in ((x, z) if y is None else (x, y, z)))


def format_pos(pos):
    if not pos or any(pos.get(k) is None for k in 'xyz'):
        return 'no position (not in a world)'
    return f'{pos["x"]:.2f} {pos["y"]:.2f} {pos["z"]:.2f}'


# ---- menu items --------------------------------------------------------------------------------
class Selector:
    """One item of the open menu (never the player's own inventory part): its id, a regex on its
    name and a regex on one of its lore lines, all on the same stack; title: a regex on the
    menu's title."""

    def __init__(self, item=None, name=None, lore=None, title=None):
        self.item = item_id(item) if item is not None else None
        self.name = regex('--name', name) if name is not None else None
        self.lore = regex('--lore', lore) if lore is not None else None
        self.title = regex('--screen', title) if title is not None else None

    def describe(self):
        parts = ([f'id {self.item}'] if self.item else []) + \
                ([f'name /{self.name.pattern}/'] if self.name else []) + \
                ([f'lore /{self.lore.pattern}/'] if self.lore else [])
        out = 'a menu item with ' + ', '.join(parts)
        return out + (f' in a menu titled /{self.title.pattern}/' if self.title else '')

    def matches(self, it):
        if not it:
            return False
        if self.item and it.get('id') != self.item:
            return False
        if self.name and not self.name.search(client.strip(it.get('name') or '')):
            return False
        if self.lore and not any(self.lore.search(client.strip(line)) for line in it.get('lore') or []):
            return False
        return True

    def find(self, screen):
        """(matching menu rows, what the screen showed): rows {idx, menu, item} of the menu part."""
        if not screen or not screen.get('open'):
            return [], 'no screen open'
        label = f'{screen.get("menuType") or screen.get("cls")} {client.quote(screen.get("title") or "")}'
        if not screen.get('container'):
            return [], f'{label} has no slots'
        if self.title and not self.title.search(client.strip(screen.get('title') or '')):
            return [], f'{label}: title does not match'
        rows = [r for r in screen.get('slots') or [] if r.get('menu') and r.get('item')]
        hits = [r for r in rows if self.matches(r['item'])]
        seen = '; '.join(short(f'{r["idx"]} {client.format_item(r["item"])}') for r in rows[:SHOWN])
        more = f'; {len(rows) - SHOWN} more' if len(rows) > SHOWN else ''
        return hits, f'{label}: {len(rows)} menu item(s), none matching' + (f': {seen}{more}' if rows else '')


def fingerprint(it):
    """What the click guard compares: the stack the selector picked, as the driver reports it."""
    return {k: it[k] for k in ('id', 'count', 'name', 'lore') if it.get(k) is not None}
