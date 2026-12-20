"""Tests for expect's inventory, menu-item and position conditions, click by item, and do --report.
Run: python3 -m unittest discover -s tests"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import cli, client, conditions, drivers, players, report  # noqa: E402


def scratch_dir():
    """A temporary dir on disk (never /tmp, which is RAM-backed on the dev host)."""
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv) or 0
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def stack(id_, count=1, name=None, lore=None):
    return {'id': id_, 'count': count, **({'name': name} if name is not None else {}),
            **({'lore': lore} if lore is not None else {})}


def menu(title='Shop', rows=(), container_id=3, size=27, revision=7):
    return {'open': True, 'container': True, 'menuType': 'minecraft:generic_9x3', 'title': title,
            'containerId': container_id, 'size': size, 'cursor': None, 'revision': revision,
            'slots': [{'idx': i, 'menu': i < size, 'item': it} for i, it in rows]}


SHOP = menu(rows=[(11, stack('minecraft:emerald', 1, 'Buy', ['Price: 5', 'Click to buy'])),
                  (13, stack('minecraft:emerald', 1, 'Sell', ['Price: 3'])),
                  (15, stack('minecraft:barrier', 1, 'Close')),
                  (27, stack('minecraft:emerald', 64, 'Buy', ['Price: 5']))])  # own inventory part


class Clock:
    """time for cli: a monotonic clock that only sleep() and a driver's reads (`cost`) advance."""

    def __init__(self):
        self.now, self.sleeps = 100.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self):
        return self.now


class Driver:
    """A scripted driver: screens/invs/huds are returned in turn (the last one repeats); each
    screen read costs `cost` seconds of the test clock."""
    kind, name = 'bot', 'e2e_tester'

    def __init__(self, screens=(), invs=(), huds=(), clicks=(), cost=0.0):
        self.screens, self.invs, self.huds, self.click_results = list(screens), list(invs), list(huds), list(clicks)
        self.clicks, self.cost, self.clock, self.reads = [], cost, None, 0

    @staticmethod
    def _next(seq):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def screen(self, all_slots=False, as_json=False, revision=False):
        self.reads += 1
        if self.clock:
            self.clock.now += self.cost
        return self._next(self.screens)

    def inv(self, as_json=False):
        return self._next(self.invs)

    def hud(self, as_json=False):
        return self._next(self.huds)

    def click(self, clicks, guard=None):
        self.clicks.append((clicks, guard))
        result = self._next(self.click_results)
        if isinstance(result, Exception):
            raise result
        return result


class CliCase(unittest.TestCase):
    STATE = {'run_id': 'r1', 'players': [{'name': 'e2e_tester', 'driver': 'bot'}]}

    def drive(self, driver, argv, state=None, run_dir=Path('.'), clock=None):
        self.clock = driver.clock = clock or Clock()
        with mock.patch.object(cli, 'resolve', return_value=(run_dir, state or self.STATE)), \
                mock.patch.object(cli.drivers, 'for_player', return_value=driver), \
                mock.patch.object(cli, 'time', self.clock):
            return run_cli(argv)


class ConditionTest(unittest.TestCase):
    def test_item_ids(self):
        self.assertEqual(conditions.item_id('diamond'), 'minecraft:diamond')
        self.assertEqual(conditions.item_id('mypack:coin'), 'mypack:coin')
        for bad in ('', 'Diamond', 'a b', 'x:y:z', 'minecraft:'):
            with self.assertRaises(ValueError):
                conditions.item_id(bad)

    def test_inventory_counts_stacks_and_offhand_once(self):
        inv = {'selected': 0, 'held': stack('minecraft:diamond', 5), 'offhand': stack('minecraft:diamond', 2),
               'armor': {'head': stack('minecraft:diamond', 1)},
               'items': [{'idx': 0, 'item': stack('minecraft:diamond', 5)},
                         {'idx': 9, 'item': stack('minecraft:diamond', 3)},
                         {'idx': 10, 'item': stack('minecraft:dirt', 9)}]}
        self.assertEqual(conditions.inventory_count(inv, 'minecraft:diamond'), (10, ['0', '9', 'offhand']))
        self.assertEqual(conditions.inventory_count(inv, 'minecraft:stone'), (0, []))

    def test_near(self):
        pos = {'x': 10.4, 'y': -60.0, 'z': 5.9}
        self.assertTrue(conditions.near(pos, (10, -60, 5), 1))
        self.assertFalse(conditions.near(pos, (10, -60, 5), 0.5))
        self.assertTrue(conditions.near(pos, (10, None, 6), 0.5))
        self.assertFalse(conditions.near(pos, (10, -58, 6), 0.5))
        self.assertFalse(conditions.near({}, (0, None, 0), 100))
        self.assertTrue(conditions.near({'x': 1.0, 'y': 2.0, 'z': 3.0}, (1, 2, 3), 0))

    def test_selector_matches_one_stack_of_the_menu_part(self):
        hits, _ = conditions.Selector('emerald', 'Buy').find(SHOP)
        self.assertEqual([r['idx'] for r in hits], [11])  # slot 27 is the player's own inventory
        hits, _ = conditions.Selector(lore='^Price: 3$').find(SHOP)
        self.assertEqual([r['idx'] for r in hits], [13])
        # name and lore on the same stack: Sell has Price: 3, Buy does not
        self.assertEqual(conditions.Selector(name='Buy', lore='Price: 3').find(SHOP)[0], [])
        self.assertEqual(len(conditions.Selector('emerald').find(SHOP)[0]), 2)
        hits, last = conditions.Selector('emerald', title='^Bank$').find(SHOP)
        self.assertEqual(hits, [])
        self.assertIn('title does not match', last)
        self.assertEqual(conditions.Selector('emerald').find({'open': False}), ([], 'no screen open'))
        with self.assertRaises(ValueError):
            conditions.Selector(name='(')

    def test_selector_diagnostics_are_bounded(self):
        many = menu(rows=[(i, stack('minecraft:stone', 1, 'x' * 300)) for i in range(20)])
        _, last = conditions.Selector('emerald').find(many)
        self.assertIn('20 menu item(s), none matching', last)
        self.assertIn('17 more', last)
        self.assertLess(len(last), 400)


class ExpectTest(CliCase):
    def test_inventory_item(self):
        inv = lambda n: {'items': [{'idx': 3, 'item': stack('minecraft:diamond', n)}], 'offhand': None}
        d = Driver(invs=[inv(1), inv(4)])
        code, out, err = self.drive(d, ['expect', 'r1', '--inv', 'diamond', '--count', '3'])
        self.assertEqual((code, out), (0, 'inventory: 4 minecraft:diamond in 3\n'))
        code, out, err = self.drive(Driver(invs=[inv(1)]), ['expect', 'r1', '--inv', 'diamond', '--count', '3',
                                                             '--timeout', '0'])
        self.assertEqual(code, 1)
        self.assertIn('waiting for at least 3 minecraft:diamond in the inventory (last: 1 minecraft:diamond in 3)', err)

    def test_menu_item(self):
        code, out, _ = self.drive(Driver(screens=[{'open': False}, SHOP]),
                                  ['expect', 'r1', '--item', 'emerald', '--lore', 'Price: \\d', '--screen', 'Shop'])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ['menu item: 11 minecraft:emerald x1 "Buy" | Price: 5 | Click to buy',
                                            'menu item: 13 minecraft:emerald x1 "Sell" | Price: 3'])
        code, _, err = self.drive(Driver(screens=[SHOP]), ['expect', 'r1', '--name', 'Gold', '--timeout', '0'])
        self.assertEqual(code, 1)
        self.assertIn('a menu item with name /Gold/', err)
        self.assertIn('3 menu item(s), none matching: 11 minecraft:emerald', err)

    def test_near(self):
        hud = lambda x: {'player': {'x': x, 'y': -60.0, 'z': 5.5}}
        code, out, _ = self.drive(Driver(huds=[hud(0.0), hud(9.6)]), ['expect', 'r1', '--near', '10', '-60', '5'])
        self.assertEqual((code, out), (0, 'near: at 9.60 -60.00 5.50\n'))
        code, _, err = self.drive(Driver(huds=[hud(0.0)]),
                                  ['expect', 'r1', '--near', '10', '5', '--tolerance', '2', '--timeout', '0'])
        self.assertEqual(code, 1)
        self.assertIn('the player within 2 of 10 5 on each axis (last: at 0.00 -60.00 5.50)', err)

    def test_existing_conditions_still_work(self):
        code, out, _ = self.drive(Driver(screens=[SHOP]), ['expect', 'r1', '--screen', 'Sh'])
        self.assertEqual((code, out), (0, 'screen: minecraft:generic_9x3 "Shop"\n'))
        code, out, _ = self.drive(Driver(screens=[SHOP, {'open': False}]), ['expect', 'r1', '--no-screen'])
        self.assertEqual((code, out), (0, 'no screen open\n'))
        code, out, _ = self.drive(Driver(huds=[{'actionbar': 'Saved!'}]), ['expect', 'r1', '--actionbar', 'Saved'])
        self.assertEqual((code, out), (0, 'actionbar: Saved!\n'))

    def test_usage_errors_exit_2(self):
        for argv in (['--inv', 'diamond', '--screen', 'x'], [], ['--count', '2', '--chat', 'x'],
                     ['--inv', 'diamond', '--count', '0'], ['--tolerance', '1', '--inv', 'diamond'],
                     ['--near', '1', '2', '3', '4'], ['--near', '1'], ['--near', 'nan', '1'],
                     ['--near', '1', '1', '--tolerance', '-1'], ['--inv', 'Not An Id'],
                     ['--name', '('], ['--chat', '['], ['--item', 'x', '--no-screen'],
                     ['--chat', 'x', '--timeout', 'inf'], ['--chat', 'x', '--timeout', '-1'],
                     ['--chat', 'x', '--timeout', 'nan']):
            code, _, err = self.drive(Driver(), ['expect', 'r1', *argv])
            self.assertEqual(code, 2, (argv, err))
            self.assertNotIn('Traceback', err)


class ClickByItemTest(CliCase):
    AFTER = menu(rows=[(11, stack('minecraft:emerald', 1, 'Bought', ['Price: 5']))])

    def ok(self):
        return {'before': SHOP, 'after': self.AFTER, 'settledMs': 200}

    def test_clicks_the_one_match_once_with_a_guard(self):
        d = Driver(screens=[{'open': False}, SHOP], clicks=[self.ok()])
        code, out, err = self.drive(d, ['click', 'r1', '--name', '^Buy$', '--shift'])
        self.assertEqual(code, 0, err)
        self.assertEqual(d.clicks, [([(11, 0, 'QUICK_MOVE')],
                                     {'containerId': 3, 'title': 'Shop', 'revision': 7, 'size': 27, 'slot': 11, 'item': {
                                         'id': 'minecraft:emerald', 'count': 1, 'name': 'Buy',
                                         'lore': ['Price: 5', 'Click to buy']}})])
        self.assertTrue(out.startswith('clicked 11: minecraft:emerald x1 "Buy" | Price: 5 | Click to buy\n11: '), out)

    def test_json(self):
        d = Driver(screens=[SHOP], clicks=[self.ok()])
        code, out, _ = self.drive(d, ['click', 'r1', '--lore', 'Price: 3', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['selected']['slot'], 13)

    def test_ambiguous_or_missing_clicks_nothing(self):
        d = Driver(screens=[SHOP])
        code, _, err = self.drive(d, ['click', 'r1', '--item', 'emerald'])
        self.assertEqual((code, d.clicks), (1, []))
        self.assertIn('2 menu slots match a menu item with id minecraft:emerald (11, 13)', err)
        d = Driver(screens=[SHOP])
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Gold', '--timeout', '0'])
        self.assertEqual((code, d.clicks), (1, []))
        self.assertIn('timed out after 0 s', err)
        self.assertIn('nothing clicked', err)
        d = Driver(screens=[SHOP])  # the matching stack in the player's own inventory is never clicked
        code, _, _ = self.drive(d, ['click', 'r1', '--item', 'emerald', '--name', 'Buy', '--screen', 'Bank',
                                    '--timeout', '0'])
        self.assertEqual((code, d.clicks), (1, []))

    def test_a_stale_slot_selects_again_and_a_sent_click_is_never_repeated(self):
        moved = menu(rows=[(12, stack('minecraft:emerald', 1, 'Buy', ['Price: 5']))], container_id=4)
        d = Driver(screens=[SHOP, moved], clicks=[{'stale': 'slot 11 changed before the click was sent'}, self.ok()])
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy'])
        self.assertEqual(code, 0, err)
        self.assertEqual([(c[0][0][0], c[1]['containerId']) for c in d.clicks], [(11, 3), (12, 4)])
        d = Driver(screens=[SHOP], clicks=[client.ClientError('bot host did not answer')])
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy'])
        self.assertEqual((code, len(d.clicks)), (1, 1))
        self.assertIn('bot host did not answer', err)
        d = Driver(screens=[SHOP], clicks=[{'stale': 'the menu changed before the click was sent'}])
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0'])
        self.assertEqual(code, 1)
        self.assertIn('the menu changed before the click was sent; nothing clicked', err)

    def test_the_deadline_bounds_every_wait_and_every_dispatch(self):
        late = menu(rows=[(11, stack('minecraft:emerald', 1, 'Buy'))])
        d = Driver(screens=[{'open': False}, late], clicks=[self.ok()], cost=0.005)
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0.01'])
        self.assertEqual((code, d.clicks, d.reads), (1, [], 1))  # no second look starts at the deadline
        self.assertTrue(all(x <= 0.01 for x in self.clock.sleeps), self.clock.sleeps)
        self.assertIn('timed out after 0.01 s', err)
        d = Driver(screens=[late], clicks=[self.ok()], cost=0.05)  # a slow first look
        code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0.01'])
        self.assertEqual((code, d.clicks, d.reads), (1, [], 1))
        self.assertIn('(last: slot 11 matched after the deadline); nothing clicked', err)
        find = conditions.Selector.find

        def slow_find(sel, screen):
            self.clock.now += 0.05
            return find(sel, screen)
        d = Driver(screens=[late], clicks=[self.ok()])  # a fast look, a slow match
        with mock.patch.object(conditions.Selector, 'find', slow_find):
            code, _, err = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0.01'])
        self.assertEqual((code, d.clicks), (1, []))
        self.assertIn('slot 11 matched after the deadline', err)
        d = Driver(screens=[{'open': False}, late], clicks=[self.ok()])
        code, _, _ = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0'])
        self.assertEqual((code, d.clicks, d.reads), (1, [], 1))  # one immediate look
        d = Driver(screens=[late], clicks=[self.ok()], cost=0.05)
        code, _, _ = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0'])
        self.assertEqual((code, len(d.clicks)), (0, 1))  # ... which may click
        d = Driver(screens=[SHOP], clicks=[{'stale': 'the menu changed before the click was sent'}, self.ok()],
                   cost=0.3)
        code, _, _ = self.drive(d, ['click', 'r1', '--name', 'Buy', '--timeout', '0.5'])
        self.assertEqual((code, len(d.clicks)), (1, 1))  # no second dispatch after the deadline
        self.assertEqual(self.clock.sleeps, [0.2])
        d = Driver(screens=[{'open': False}])
        code, _, _ = self.drive(d, ['expect', 'r1', '--name', 'Buy', '--timeout', '0.3'])
        self.assertEqual(code, 1)
        self.assertEqual([round(x, 3) for x in self.clock.sleeps], [0.2, 0.1])

    def test_slot_clicks_are_unchanged(self):
        d = Driver(screens=[SHOP], clicks=[self.ok()])
        code, out, _ = self.drive(d, ['click', 'r1', '11', '--right'])
        self.assertEqual((code, d.clicks), (0, [([(11, 1, 'PICKUP')], None)]))

    def test_usage_errors(self):
        for argv in (['11', '--name', 'Buy'], ['--outside', '--name', 'Buy'], ['11', '--timeout', '3'],
                     ['11', '--screen', 'Shop'], ['--item', 'Bad Id'], ['--lore', '('],
                     ['--name', 'x', '--timeout', 'nan']):
            d = Driver(screens=[SHOP])
            code, _, err = self.drive(d, ['click', 'r1', *argv])
            self.assertEqual((code, d.clicks), (2, []), (argv, err))
        d = Driver(screens=[SHOP])  # a bad mode combination fails before any wait (as before: exit 1)
        code, _, _ = self.drive(d, ['click', 'r1', '--name', 'Buy', '--shift', '--drop'])
        self.assertEqual((code, d.clicks), (1, []))

    def test_bot_guarded_clicks_use_their_own_op(self):
        state = {'run_id': 'r1', 'players': [{'name': 'e2e_tester', 'driver': 'bot'}]}
        bot = drivers.BotDriver(state, state['players'][0])
        calls = []

        def answer(st, reqs, timeout=None):
            calls.append(reqs[0])
            if reqs[0]['op'] == 'click_guarded':
                raise players.PlayerError('unknown op click_guarded')
            return [{'before': {'open': False}, 'after': {'open': False}}]
        with mock.patch.object(drivers.players, 'call', side_effect=answer):
            bot.click([(11, 0, 'PICKUP')])
            with self.assertRaises(client.ClientError) as e:
                bot.click([(11, 0, 'PICKUP')], guard={'containerId': 3, 'slot': 11})
        self.assertIn('start a new run', str(e.exception))
        self.assertEqual([c['op'] for c in calls], ['click', 'click_guarded'])  # no unguarded fallback
        self.assertNotIn('guard', calls[0])
        with mock.patch.object(drivers.players, 'call', return_value=[{'stale': 'the menu closed before the click was sent'}]):
            self.assertEqual(bot.click([(11, 0, 'PICKUP')], guard={'slot': 11}),
                             {'stale': 'the menu closed before the click was sent'})
        with mock.patch.object(drivers.players, 'call', return_value=[{'open': False}]) as call:
            bot.screen()
            bot.screen(revision=True)
        self.assertNotIn('revision', call.call_args_list[0].args[1][0])
        self.assertTrue(call.call_args_list[1].args[1][0]['revision'])

    def test_client_revision_is_private(self):
        state = {'run_id': 'r1', 'players': [{'name': 'e2e_tester', 'driver': 'client'}]}
        cam = drivers.ClientDriver(state, state['players'][0])
        raw = {**SHOP, 'cls': 'ContainerScreen', 'stateId': 42}
        raw.pop('revision')
        with mock.patch.object(drivers.client, 'run_script', return_value=(None, raw)):
            self.assertNotIn('revision', cam.screen())
            self.assertNotIn('stateId', cam.screen())
            self.assertEqual(cam.screen(revision=True)['revision'], 42)

    def test_do_and_shot_steps_pass_the_selector_through(self):
        self.assertEqual(cli.do_argv("click --name 'Buy now' --lore Price", 'R', 'p'),
                         ['click', 'R', '--as', 'p', '--name', 'Buy now', '--lore', 'Price'])


class ReportTest(CliCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.evidence = Path(self.tmp.name) / 'evidence'
        self.state = {**self.STATE, 'evidence_dir': str(self.evidence)}

    def tearDown(self):
        self.tmp.cleanup()

    def do(self, steps, codes, report_name='ci'):
        ran = []

        def sub(argv):
            ran.append(argv[0])
            got = codes.get(argv[0], 0)
            if isinstance(got, BaseException):
                raise got
            return got
        with mock.patch.object(cli, 'run_subcommand', side_effect=sub):
            code, out, err = self.drive(Driver(), ['do', 'r1', *(['--report', report_name] if report_name is not None else []),
                                                   *steps], state=self.state)
        return code, out, err, ran

    def test_failure_skips_later_steps_and_keeps_output(self):
        steps = ['console minecraft:give e2e_tester diamond', 'cmd login hunter2', 'say my secret',
                 'click --name Buy', 'expect --inv diamond', 'screen']
        code, out, err, ran = self.do(steps, {'expect': 1})
        plain = self.do(steps, {'expect': 1}, report_name=None)
        self.assertEqual((code, out), plain[:2])  # stdout and the exit code as without --report
        self.assertEqual(code, 1)
        self.assertEqual(ran, ['console', 'cmd', 'say', 'click', 'expect'])
        self.assertIn('step 5 failed (exit 1); 1 later step(s) not run', err)
        doc = json.loads((self.evidence / 'ci.report.json').read_text())
        self.assertEqual((doc['tests'], doc['passed'], doc['failed'], doc['skipped'], doc['exit']), (6, 4, 1, 1, 1))
        self.assertEqual([s['step'] for s in doc['steps']],
                         ['console …', 'cmd …', 'say …', 'click --name Buy', 'expect --inv diamond', 'screen'])
        self.assertEqual([s['status'] for s in doc['steps']], ['passed'] * 4 + ['failed', 'skipped'])
        self.assertEqual(doc['steps'][5]['reason'], 'not run: step 5 failed')
        raw = (self.evidence / 'ci.junit.xml').read_text() + (self.evidence / 'ci.report.json').read_text()
        for secret in ('hunter2', 'my secret', 'give'):
            self.assertNotIn(secret, raw)
        suite = ET.fromstring((self.evidence / 'ci.junit.xml').read_text()).find('testsuite')
        self.assertEqual((suite.get('tests'), suite.get('failures'), suite.get('skipped')), ('6', '1', '1'))
        cases = suite.findall('testcase')
        self.assertEqual(cases[4].find('failure').get('message'), 'exit 1')
        self.assertIsNotNone(cases[5].find('skipped'))
        self.assertEqual(cases[0].get('name'), '1 console …')

    def test_all_pass(self):
        code, out, err, _ = self.do(['screen', 'inv'], {})
        self.assertEqual((code, out), (0, '# screen\n# inv\n'))
        doc = json.loads((self.evidence / 'ci.report.json').read_text())
        self.assertEqual((doc['passed'], doc['failed'], doc['skipped'], doc['exit']), (2, 0, 0, 0))
        self.assertIn('ci.junit.xml', err)

    def test_escaping(self):
        self.do(['expect --chat "a<b>&\x01\x1b[0m\u2028"'], {})
        text = (self.evidence / 'ci.junit.xml').read_text()
        name = ET.fromstring(text).find('testsuite/testcase').get('name')
        self.assertEqual(name, "1 expect --chat 'a<b>&\\x01\\x1b[0m\u2028'")
        self.assertEqual(report.clean('a\x00\ud800\ufffe\x9b'), 'a\\x00\\ud800\\ufffe\\x9b')

    def test_hidden_steps_stay_hidden_however_they_are_spelt(self):
        steps = ['cmd\tlogin\tcanary1', "'cmd' login canary2", 'say\ncanary3', 'click\t--name\tBuy',
                 'expect --inv diamond', 'console\tcanary4', 'run sign line1=canary5', "mc mc_execute '{\"c\":\"canary6\"}'"]
        code, _, _, ran = self.do(steps, {'expect': 2})
        self.assertEqual((code, ran), (2, ['cmd', 'cmd', 'say', 'click', 'expect']))
        raw = (self.evidence / 'ci.junit.xml').read_text() + (self.evidence / 'ci.report.json').read_text()
        self.assertNotIn('canary', raw)
        doc = json.loads((self.evidence / 'ci.report.json').read_text())
        self.assertEqual([s['step'] for s in doc['steps']],
                         ['cmd …', 'cmd …', 'say …', 'click --name Buy', 'expect --inv diamond', 'console …',
                          'run …', 'mc …'])
        self.assertEqual([s['status'] for s in doc['steps']], ['passed'] * 4 + ['failed'] + ['skipped'] * 3)

    def test_a_report_that_cannot_be_written_keeps_the_step_exit_code(self):
        self.evidence.mkdir()
        (self.evidence / 'ci.junit.xml').mkdir()  # in the way: the rename fails
        code, out, err, _ = self.do(['screen', 'expect --inv diamond'], {'expect': 2})
        self.assertEqual((code, out), (2, '# screen\n# expect --inv diamond\n'))
        self.assertIn("do: report 'ci' not written", err)
        code, _, err, _ = self.do(['screen'], {})
        self.assertEqual(code, 1)  # the steps passed, the report did not
        self.assertIn("do: report 'ci' not written", err)

    def test_an_interrupted_do_leaves_its_report_and_goes_on(self):
        with self.assertRaises(KeyboardInterrupt):
            with mock.patch.object(cli, 'run_subcommand', side_effect=[0, KeyboardInterrupt()]), \
                    mock.patch.object(cli, 'resolve', return_value=(Path('.'), self.state)), \
                    mock.patch.object(cli.drivers, 'for_player', return_value=Driver()), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                cli.main(['do', 'r1', '--report', 'ci', 'screen', 'inv', 'hud'])
        doc = json.loads((self.evidence / 'ci.report.json').read_text())
        self.assertEqual([(s['status'], s.get('exit'), s.get('note'), s.get('reason')) for s in doc['steps']],
                         [('passed', 0, None, None), ('failed', 130, 'interrupted', None),
                          ('skipped', None, None, 'not run: step 2 was interrupted')])
        self.assertEqual(doc['exit'], 130)
        case = ET.fromstring((self.evidence / 'ci.junit.xml').read_text()).findall('testsuite/testcase')[1]
        self.assertEqual(case.find('failure').get('message'), 'exit 130 (interrupted)')

    def test_bad_names_write_nothing(self):
        for name in ('../x', 'a/b', '.hidden', '', 'x' * 65, 'state\n'):
            code, _, err, ran = self.do(['screen'], {}, report_name=name)
            self.assertEqual((code, ran), (2, []), name)
        self.assertFalse(self.evidence.exists() and any(self.evidence.iterdir()))

    def test_a_link_in_the_way_is_replaced_not_followed(self):
        self.evidence.mkdir()
        target = Path(self.tmp.name) / 'outside.txt'
        target.write_text('keep')
        (self.evidence / 'ci.report.json').symlink_to(target)
        self.do(['screen'], {})
        self.assertEqual(target.read_text(), 'keep')
        self.assertFalse((self.evidence / 'ci.report.json').is_symlink())


if __name__ == '__main__':
    unittest.main()
