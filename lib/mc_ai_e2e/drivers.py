"""Player drivers: who serves a player's commands. `bot` asks the run's bot host over
players.sock; `client` runs lib/groovy scripts in the camera (the host's real client, leased to
the run) through its MCP bridge.
Both return the same structures (normalised by normalize.py), so one renderer prints the output of
either. A player's driver is the `driver` field of its state.json entry; switching a player to
another driver means changing that field and reconnecting the player through the new driver."""
import json

from . import client, normalize, players, recipes

ClientError = client.ClientError
NEEDS_CLIENT = '{what} needs the camera (the real client), and {who}'


def needs_client(state, player, what):
    """Raise ClientError unless `player` is on the camera."""
    if player['driver'] == 'client':
        return
    owner = players.client_player(state)
    who = (f'{player["name"]} is a bot (the camera shows {owner["name"]}: use --as {owner["name"]})'
           if owner else client.no_camera(state) + f' (or one picture: `mc-ai-e2e shot <run> <name> --do ...`)')
    raise ClientError(NEEDS_CLIENT.format(what=what, who=who))


def for_player(state, player):
    return (ClientDriver if player['driver'] == 'client' else BotDriver)(state, player)


class Driver:
    kind = None

    def __init__(self, state, player):
        self.state, self.player, self.name = state, player, player['name']

    # Every method returns canonical data (normalize.py); errors are ClientError.
    def cmd(self, command, wait, as_json=False, wait_screen=None, say=False):
        raise NotImplementedError

    def chat(self, limit, as_json=False):
        """{'messages': newest first, each {addedTime, plain[, json]}}"""
        raise NotImplementedError

    def screen(self, all_slots=False, as_json=False, revision=False):
        """revision=True (a click by item only): an open container also carries `revision`, which
        changes with every change of the menu; the click hands it back in its guard."""
        raise NotImplementedError

    def click(self, clicks, guard=None):
        """guard {containerId, title, revision, slot, item} (a click by item): send the clicks only
        while that menu is open unchanged and that slot holds that stack (conditions.fingerprint);
        else {'stale': reason}, nothing sent."""
        raise NotImplementedError

    def close(self):
        raise NotImplementedError

    def inv(self, as_json=False):
        raise NotImplementedError

    def item(self, where, slot, only=None, defaults=False):
        raise NotImplementedError

    def hud(self, as_json=False):
        raise NotImplementedError

    def hotbar(self, index):
        raise NotImplementedError

    def rejoin(self, timeout):
        raise NotImplementedError

    def use_block(self, x, y, z):
        """Right-click a block (open a chest); selftest only until world recipes exist."""
        raise NotImplementedError

    def run_recipe(self, name, params, timeout_ms=None, as_json=False):
        """`mc-ai-e2e run`: (printed text, result); the client runs lib/groovy/<name>.groovy, a bot
        the bot host's recipe of the same name (recipes.py)."""
        raise NotImplementedError

    def look(self):
        """What the crosshair hits: {type: BLOCK|ENTITY|MISS, ...}."""
        raise ClientError(self.world_only('look'))

    def entities(self, range_, type_=None):
        raise ClientError(self.world_only('entities'))

    def block(self, x, y, z):
        raise ClientError(self.world_only('block'))

    def world_only(self, what):
        return (f'{what} reads a bot\'s world view; for the real client use `mc-ai-e2e mc R '
                f'{ {"look": "mc_execute", "entities": "mc_nearby_entities", "block": "mc_block_details"}[what]} ...` '
                '(see the recipes section of the guide), or `--as` a bot player')


class ClientDriver(Driver):
    kind = 'client'

    def cmd(self, command, wait, as_json=False, wait_screen=None, say=False):
        wait_ms = int(wait * 1000)
        screen_ms = int(wait_screen * 1000) if wait_screen else 0
        base = {'phase': 'base', **({'say': command} if say else {})}
        before = [client.script('cmd', base)] + ([] if say else [('mc_run_command', {'command': command})])
        _, v = client.run_script(self.state, 'cmd', {'phase': 'poll', 'waitMs': wait_ms, 'json': as_json,
                                                     'waitScreenMs': screen_ms},
                                 timeout_ms=max(wait_ms, screen_ms) + 5000, before=before)
        return normalize.cmd_result(client.inflate(v))

    def chat(self, limit, as_json=False):
        results = client.bridge(self.state, [('mc_chat_history', {'limit': min(limit, 100), 'includeJson': as_json})])
        messages = json.loads(client.result_text(results[0])).get('messages', [])
        return {'messages': normalize.chat_messages(client.inflate(messages))}

    def screen(self, all_slots=False, as_json=False, revision=False):
        _, v = client.run_script(self.state, 'screen', {'all': all_slots, 'json': as_json})
        out = normalize.screen(client.inflate(v))
        if revision and out.get('container'):
            out['revision'] = v.get('stateId')
        return out

    def click(self, clicks, guard=None):
        _, v = client.run_script(self.state, 'click', {'clicks': [list(c) for c in clicks], 'maxMs': 1000,
                                                       **({'guard': guard} if guard else {})},
                                 timeout_ms=15000)
        return {'stale': v['stale']} if v.get('stale') else normalize.click(v)

    def close(self):
        _, v = client.run_script(self.state, 'close', {})
        return {'before': normalize.screen_key(v['before']), 'after': normalize.screen_key(v['after'])}

    def inv(self, as_json=False):
        _, v = client.run_script(self.state, 'inv', {'json': as_json})
        return normalize.inventory(client.inflate(v))

    def item(self, where, slot, only=None, defaults=False):
        _, v = client.run_script(self.state, 'item', {'where': where, 'slot': slot, 'only': only,
                                                      'defaults': defaults})
        v = dict(v)
        if 'components' in v:
            v['components'] = {k: (None if x is None else client.parse_json_text(x))
                               for k, x in v['components'].items()}
        return normalize.item_detail(v)

    def hud(self, as_json=False):
        _, v = client.run_script(self.state, 'hud', {'json': as_json})
        return normalize.hud(client.inflate(v))

    def hotbar(self, index):
        _, v = client.run_script(self.state, 'hotbar', {'slot': index})
        return {'selected': v['selected'], 'held': normalize.item(v.get('held'))}

    def rejoin(self, timeout):
        address = f'127.0.0.1:{self.state["ports"]["server"]}'
        _, v = client.run_script(self.state, 'leave', {}, after=[
            ('mc_join_server', {'address': address, 'timeoutSeconds': timeout}),
            ('mc_wait_until_in_world', {'timeoutSeconds': timeout})])
        return {'left': bool(v.get('left'))}

    def use_block(self, x, y, z):
        _, v = client.run_script(self.state, 'look', {'x': x, 'y': y, 'z': z, 'use': True})
        client.run_script(self.state, 'wait', {'screen': 'open', 'timeoutMs': 3000}, timeout_ms=8000)
        return v

    def run_recipe(self, name, params, timeout_ms=None, as_json=False):
        return client.run_script(self.state, name, params, timeout_ms=timeout_ms)


class BotDriver(Driver):
    kind = 'bot'

    def call(self, op, timeout=None, **args):
        try:
            return players.call(self.state, [{'op': op, 'player': self.name, **args}], timeout)[0]
        except players.PlayerError as e:
            raise ClientError(str(e))

    def cmd(self, command, wait, as_json=False, wait_screen=None, say=False):
        return normalize.cmd_result(self.call('cmd', text=command, waitMs=int(wait * 1000), json=as_json,
                                              waitScreenMs=int(wait_screen * 1000) if wait_screen else 0,
                                              chat=say))

    def chat(self, limit, as_json=False):
        v = self.call('chat', limit=limit, json=as_json)
        return {'messages': normalize.chat_messages(v['messages'])}

    def screen(self, all_slots=False, as_json=False, revision=False):
        return normalize.screen(self.call('screen', all=all_slots, json=as_json, **({'revision': True} if revision else {})))

    def click(self, clicks, guard=None):
        if not guard:
            return normalize.click(self.call('click', clicks=[list(c) for c in clicks], maxMs=1000))
        try:  # its own op: a bot host from before guarded clicks refuses it instead of clicking unguarded
            v = self.call('click_guarded', clicks=[list(c) for c in clicks], maxMs=1000, guard=guard)
        except ClientError as e:
            if 'unknown op click_guarded' in str(e):
                raise ClientError(f'the bot host of this run predates clicks by item, so nothing was clicked; '
                                  f'start a new run (`down`, then `up`) or click a slot')
            raise
        return {'stale': v['stale']} if v.get('stale') else normalize.click(v)

    def close(self):
        v = self.call('close')
        return {'before': normalize.screen_key(v['before']), 'after': normalize.screen_key(v['after'])}

    def inv(self, as_json=False):
        return normalize.inventory(self.call('inv', json=as_json))

    def item(self, where, slot, only=None, defaults=False):
        if defaults:
            needs_client(self.state, self.player, 'item --defaults (the item type\'s own components)')
        return normalize.item_detail(self.call('item', where=where, slot=slot, only=only))

    def hud(self, as_json=False):
        return normalize.hud(self.call('hud', json=as_json))

    def hotbar(self, index):
        v = self.call('hotbar', slot=index)
        return {'selected': v['selected'], 'held': normalize.item(v.get('held'))}

    def rejoin(self, timeout):
        v = self.call('rejoin', timeout=timeout + 10, port=self.state['ports']['server'])
        return {'left': bool(v.get('left'))}

    def use_block(self, x, y, z):
        return self.call('use_block', x=x, y=y, z=z)

    def run_recipe(self, name, params, timeout_ms=None, as_json=False):
        try:
            why = recipes.client_only(name)
            if why:
                raise ClientError(why)
            args = recipes.validate(name, params)
            op, args = recipes.translate(name, args)
        except recipes.RecipeError as e:
            raise ClientError(str(e))
        wait_ms = int(args.get('timeoutMs') or 0) + int(args.get('ms') or 0) + 30000
        v = self.call('recipe', timeout=(timeout_ms or wait_ms) / 1000 + 10, name=op, args=args)
        return None, (v if as_json else recipes.format_result(op, v))

    def look(self):
        return self.call('look')

    def entities(self, range_, type_=None):
        return self.call('entities', range=range_, type=type_)

    def block(self, x, y, z):
        return self.call('block', x=x, y=y, z=z)
