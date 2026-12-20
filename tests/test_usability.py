"""Tests for the agent-facing conveniences: --mark, do, cmd --expect, slot aliases.
Run: python3 -m unittest discover -s tests"""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import cli, client  # noqa: E402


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


class FakeDriver:
    kind, name = 'bot', 'e2e_tester'
    MESSAGES = [{'plain': f'line {i}', 'addedTime': i} for i in range(50, 0, -1)]

    def chat(self, limit, as_json=False):
        return {'messages': self.MESSAGES[:limit]}


class MarkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.run_dir = Path(self.tmp.name)
        log = self.run_dir / 'server' / 'logs' / 'latest.log'
        log.parent.mkdir(parents=True)
        log.write_text(''.join(f'[12:00:00] [Server thread/INFO]: line {i}\n' for i in range(2000)))
        self.size = log.stat().st_size
        state = {'run_id': 'r1', 'players': [{'name': 'e2e_tester', 'driver': 'bot'}]}
        self.patches = [mock.patch.object(cli, 'resolve', return_value=(self.run_dir, state)),
                        mock.patch.object(cli.drivers, 'for_player', return_value=FakeDriver())]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def marks(self):
        return json.loads((self.run_dir / 'marks.json').read_text())

    def test_log_mark_prints_one_line(self):
        code, out, _ = run_cli(['log', 'r1', '--mark'])
        self.assertEqual((code, out), (0, 'mark set\n'))
        self.assertEqual(self.marks()['server'], self.size)
        with open(self.run_dir / 'server' / 'logs' / 'latest.log', 'a') as f:
            f.write('[12:00:01] [Server thread/WARN]: after\n')
        code, out, _ = run_cli(['log', 'r1', '--since-mark'])
        self.assertEqual(out, '[12:00:01] [Server thread/WARN]: after\n')

    def test_log_since_mark_and_mark_prints_then_moves_the_mark(self):
        run_cli(['log', 'r1', '--mark'])
        code, out, _ = run_cli(['log', 'r1', '--since-mark', '--mark'])
        self.assertEqual((code, out), (0, ''))

    def test_chat_mark_prints_one_line(self):
        code, out, _ = run_cli(['chat', 'r1', '--mark'])
        self.assertEqual((code, out), (0, 'mark set\n'))
        self.assertEqual(self.marks()['chat:e2e_tester'], {'addedTime': 50, 'plain': 'line 50'})


class SlotAliasTest(unittest.TestCase):
    MENU54 = {'open': True, 'container': True, 'size': 54}
    MENU27 = {'open': True, 'container': True, 'size': 27}

    def test_aliases_follow_the_open_menu(self):
        self.assertEqual([client.resolve_slot(t, self.MENU54) for t in ('hotbar:1', 'hotbar:9', 'inv:0', 'inv:26', '12')],
                         [81, 89, 54, 80, 12])
        self.assertEqual(client.resolve_slot('hotbar:1', self.MENU27), 54)
        none = {'open': False}
        self.assertEqual([client.resolve_slot(t, none) for t in ('hotbar:1', 'hotbar:9', 'inv:0', 'inv:26', 'offhand')],
                         [0, 8, 9, 35, 40])

    def test_bad_aliases(self):
        for text in ('hotbar:0', 'hotbar:10', 'inv:27', 'chest:1', 'x'):
            with self.assertRaises(ValueError):
                client.resolve_slot(text, None)
        with self.assertRaisesRegex(ValueError, 'click --offhand'):
            client.resolve_slot('offhand', self.MENU54)

    def test_listing_aliases(self):
        self.assertEqual([client.slot_alias(i, 54) for i in (53, 54, 80, 81, 89)],
                         [None, 'inv:0', 'inv:26', 'hotbar:1', 'hotbar:9'])
        self.assertEqual([client.slot_alias(i) for i in (0, 9, 36, 40)], ['hotbar:1', 'inv:0', None, 'offhand'])
        inv = {'selected': 0, 'held': None, 'offhand': None, 'armor': {},
               'items': [{'idx': 0, 'item': {'id': 'minecraft:stone', 'count': 1}}]}
        self.assertIn('0 (hotbar:1) minecraft:stone x1', client.format_inventory(inv))

    def test_item_target_takes_an_alias(self):
        self.assertEqual(cli.item_target(['hotbar:3']), ('slot', 'hotbar:3'))
        self.assertEqual(cli.item_target(['slot', 'inv:4']), ('slot', 'inv:4'))
        self.assertEqual(cli.item_target(['slot', '7']), ('slot', 7))


class CmdExpectTest(unittest.TestCase):
    def test_flags(self):
        f = cli.split_cmd_flags(['sv', 'admin', 'reload', '--expect', 'reloaded', '--timeout', '8'])
        self.assertEqual((f['command'], f['expect'], f['timeout']), ('sv admin reload', 'reloaded', 8.0))
        self.assertEqual(cli.split_cmd_flags(['sv'])['expect'], None)
        with self.assertRaises(SystemExit):
            cli.split_cmd_flags(['sv', '--expect', '('])

    def test_match_in_the_reply_or_later(self):
        class D(FakeDriver):
            def __init__(self, lines):
                self.lines = lines

            def chat(self, limit, as_json=False):
                return {'messages': self.lines}

            def hud(self, as_json=False):
                return {'actionbar': None}
        v = {'lines': ['Reloading'], 'actionbar': None, 'title': None, 'ms': 1500, 'mark': {'addedTime': 4}}
        later = [{'plain': 'Reloaded', 'addedTime': 7}, {'plain': 'step', 'addedTime': 6},
                 {'plain': 'Reloading', 'addedTime': 5}, {'plain': 'before', 'addedTime': 4}]
        self.assertEqual(cli.expect_reply(D(later), v, re.compile('Reloaded'), 5),
                         ('Reloaded', ['step'], None))
        self.assertEqual(cli.expect_reply(D(later), v, re.compile('Reloading'), 5), (None, [], None))
        hit, shown, arrived = cli.expect_reply(D(later), v, re.compile('nope'), 0)
        self.assertEqual((hit, shown), (None, ['step', 'Reloaded']))
        self.assertIn('3 chat line(s)', arrived)

    def test_a_bot_mark_excludes_the_line_it_names(self):
        messages = [{'plain': 'new', 'addedTime': 5}, {'plain': 'old', 'addedTime': 4}]
        self.assertEqual(client.messages_since(messages, {'addedTime': 4}), ([messages[0]], True))


class DoTest(unittest.TestCase):
    def test_steps(self):
        self.assertEqual(cli.do_argv('console minecraft:give e2e_tester bundle[bundle_contents=[{id:"minecraft:diamond",count:3}]]',
                                     'R', 'p'),
                         ['console', 'R', 'minecraft:give', 'e2e_tester',
                          'bundle[bundle_contents=[{id:"minecraft:diamond",count:3}]]'])
        self.assertEqual(cli.do_argv("cmd sv admin reload --expect 'Configuration reloaded' --timeout 8", 'R', 'p'),
                         ['cmd', 'R', '--as', 'p', 'sv', 'admin', 'reload', '--expect', 'Configuration reloaded',
                          '--timeout', '8'])
        self.assertEqual(cli.do_argv('click hotbar:1 --shift', 'R', 'p'), ['click', 'R', '--as', 'p', 'hotbar:1', '--shift'])
        self.assertEqual(cli.do_argv('log --mark', 'R', 'p'), ['log', 'R', '--mark'])
        for bad in ('up --name x', 'cmd --as other sv', ''):
            with self.assertRaises(ValueError):
                cli.do_argv(bad, 'R', 'p')

    def test_stops_at_the_first_failing_step(self):
        state = {'run_id': 'r1', 'players': [{'name': 'e2e_tester', 'driver': 'bot'}]}
        ran = []
        with mock.patch.object(cli, 'resolve', return_value=(Path('.'), state)), \
                mock.patch.object(cli, 'run_subcommand', side_effect=lambda argv: ran.append(argv[0]) or
                                  (3 if argv[0] == 'click' else 0)):
            code, out, err = run_cli(['do', 'r1', 'screen', 'click 4', 'inv'])
        self.assertEqual((code, ran), (3, ['screen', 'click']))
        self.assertEqual(out, '# screen\n# click 4\n')
        self.assertIn('step 2 failed (exit 3); 1 later step(s) not run', err)


if __name__ == '__main__':
    unittest.main()
