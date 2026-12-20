"""Pure parts of the camera: lease record and state machine, idle expiry, park/stop timers, and
`shot --do` parsing. Run: python3 -m unittest discover -s tests"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import camera, cli, client, common, drivers, players  # noqa: E402


def scratch_dir():
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


class LeaseLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        patcher = mock.patch.object(common, 'runtime_dir', return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_one_holder_at_a_time_and_released_with_the_fd(self):
        self.assertIsNone(camera.lease_holder())
        fd = camera.try_lease({'run': 'run-a', 'label': 'cam-a', 'player': 'p', 'port': 25602, 'hold': False})
        self.assertIsNotNone(fd)
        self.assertIsNone(camera.try_lease({'run': 'run-b', 'player': 'q', 'port': 25603}))
        h = camera.lease_holder()
        self.assertEqual((h['run'], h['player'], h['port']), ('run-a', 'p', 25602))
        self.assertTrue(camera.holds('run-a'))
        self.assertFalse(camera.holds('run-b'))
        camera.update_lease(fd, player='other')
        self.assertEqual(camera.lease_holder()['player'], 'other')
        os.close(fd)  # the holder's process ends: the lease is free
        self.assertIsNone(camera.lease_holder())
        fd = camera.try_lease({'run': 'run-b', 'player': 'q', 'port': 25603})
        self.assertTrue(camera.holds('run-b'))
        os.close(fd)

    def test_waiters_list_only_live_processes(self):
        camera.register_waiter('run-b', 'cam-b', 'p')
        common.write_json(camera.waiters_dir() / 'dead.json', {'run': 'dead', 'pid': 2**22 + 7, 'since': 0})
        self.assertEqual([w['run'] for w in camera.waiters()], ['run-b'])
        self.assertFalse((camera.waiters_dir() / 'dead.json').exists())

    def test_describe_holder(self):
        h = {'run': 'r1', 'label': 'cam-a', 'player': 'p', 'since': 100}
        self.assertEqual(camera.describe_holder(h, now=142), 'run r1/cam-a (player p) for 42 s')
        self.assertIn('whole run', camera.describe_holder({**h, 'hold': True}, now=100))
        self.assertEqual(camera.describe_holder(None), 'free')


class LeaseStateTest(unittest.TestCase):
    def test_normal_cycle(self):
        m = camera.LeaseState()
        for state in ('waiting', 'joining', 'held', 'returning', 'free'):
            m.to(state)
        self.assertEqual(m.state, 'free')

    def test_failed_join_returns_the_player(self):
        m = camera.LeaseState().to('waiting').to('joining').to('returning').to('free')
        self.assertEqual(m.state, 'free')

    def test_run_stopping_drops_to_free(self):
        self.assertEqual(camera.LeaseState().to('waiting').to('free').state, 'free')
        self.assertEqual(camera.LeaseState().to('waiting').to('joining').to('held').to('free').state, 'free')

    def test_invalid_transitions(self):
        for path in (('held',), ('waiting', 'held'), ('waiting', 'joining', 'held', 'waiting'), ('returning',)):
            m = camera.LeaseState()
            with self.assertRaises(ValueError):
                for state in path:
                    m.to(state)


class TimerTest(unittest.TestCase):
    def test_lease_idle_expiry(self):
        self.assertFalse(camera.lease_idle_expired(100, 219, 120))
        self.assertTrue(camera.lease_idle_expired(100, 220, 120))
        self.assertFalse(camera.lease_idle_expired(100, 10**6, 120, hold=True))  # up --client
        self.assertFalse(camera.lease_idle_expired(100, 10**6, 0))  # disabled

    def test_park_then_stop(self):
        f = camera.timer_action
        self.assertIsNone(f('idle', 1000, 1059, 60, 1800))
        self.assertEqual(f('idle', 1000, 1060, 60, 1800), 'park')
        self.assertIsNone(f('parked', 1000, 2000, 60, 1800))
        self.assertEqual(f('parked', 1000, 2800, 60, 1800), 'stop')
        self.assertEqual(f('idle', 1000, 2800, 60, 1800), 'stop')  # stop wins over park

    def test_no_timers_while_leased_or_starting_or_disabled(self):
        f = camera.timer_action
        for state in ('leased', 'starting', 'failed', 'stopping'):
            self.assertIsNone(f(state, 0, 10**6, 60, 1800))
        self.assertIsNone(f('idle', 0, 10**6, 0, 0))
        self.assertEqual(f('idle', 0, 10**6, 0, 1800), 'stop')
        self.assertIsNone(f('idle', None, 10**6, 60, 1800))

    def test_park_reclaim_steps(self):
        mb = 2**20
        self.assertEqual(camera.park_target(1000 * mb, 64 * mb, 64 * mb), 64 * mb)
        self.assertEqual(camera.park_target(100 * mb, 64 * mb, 64 * mb), 36 * mb)
        self.assertEqual(camera.park_target(60 * mb, 64 * mb, 64 * mb), 0)


class DoStepTest(unittest.TestCase):
    def test_steps_become_player_subcommands(self):
        self.assertEqual(camera.parse_do('cmd sv --wait-screen 6', 'r1', 'p'),
                         ['cmd', 'r1', '--as', 'p', 'sv', '--wait-screen', '6'])
        self.assertEqual(camera.parse_do('click 12 --shift', 'r1', 'p'), ['click', 'r1', '--as', 'p', '12', '--shift'])
        self.assertEqual(camera.parse_do("cmd msg x 'two words'", 'r', 'p')[-1], 'two words')
        self.assertEqual(camera.parse_do('run look x=1 y=2 z=3 use=true', 'r', 'p')[:5],
                         ['run', 'r', '--as', 'p', 'look'])

    def test_rejected_steps(self):
        for step in ('', 'shot x', 'camera r on', 'down', 'cmd "unclosed', 'cmd --as q sv'):
            with self.assertRaises(ValueError):
                camera.parse_do(step, 'r', 'p')

    def test_parsed_steps_reach_the_cli_parser(self):
        argv = camera.parse_do('cmd trimer --wait-screen', 'r1', 'e2e_tester')
        a = cli.parser().parse_args(argv)
        self.assertEqual((a.cmd, a.run), ('cmd', 'r1'))
        flags = cli.split_cmd_flags(a.command)
        self.assertEqual((flags['command'], flags['wait_screen'], flags['as_'] or a.as_),
                         ('trimer', cli.DEFAULT_WAIT_SCREEN, 'e2e_tester'))
        a = cli.parser().parse_args(camera.parse_do('click 12', 'r1', 'e2e_tester'))
        self.assertEqual((a.slot, a.as_), ('12', 'e2e_tester'))

    def test_shot_flags(self):
        a = cli.parser().parse_args(['shot', 'r1', 'pic', '--do', 'cmd sv', '--do', 'click 3', '--hover', '16'])
        self.assertEqual((a.do, a.hover, a.name), (['cmd sv', 'click 3'], 16, 'pic'))


class CameraGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.addCleanup(self.tmp.cleanup)
        for target, value in ((common, 'runtime_dir'), (common, 'cache_home')):
            p = mock.patch.object(target, value, return_value=Path(self.tmp.name))
            p.start()
            self.addCleanup(p.stop)

    def state(self):
        return {'run_id': 'r1', 'run_dir': self.tmp.name, 'args': {}, 'players': players.plan(['pip'])}

    def test_bridge_needs_the_lease(self):
        with self.assertRaisesRegex(client.ClientError, 'does not have the camera.*camera r1 on'):
            client.bridge_socket(self.state())
        fd = camera.try_lease({'run': 'other', 'player': 'p', 'port': 1})
        with self.assertRaisesRegex(client.ClientError, 'does not have the camera'):
            client.bridge_socket(self.state())
        os.close(fd)
        fd = camera.try_lease({'run': 'r1', 'player': 'p', 'port': 1})
        with self.assertRaisesRegex(client.ClientError, 'no bridge socket'):
            client.bridge_socket(self.state())
        self.assertTrue((Path(self.tmp.name) / 'camera-used').exists())  # counts as lease activity
        os.close(fd)

    def test_expired_lease_is_named(self):
        common.write_json(Path(self.tmp.name) / 'camera-ended.json',
                          {'player': 'pip', 'reason': 'no client command for 120 s', 'at': 1})
        with self.assertRaisesRegex(drivers.ClientError, r'lease of pip ended \(no client command for 120 s\)'):
            drivers.needs_client(self.state(), players.find(self.state()), 'record')

    def test_mc_join_guard_uses_the_run_port_and_camera_bridge(self):
        ports = {'bridge': 9886, 'server': 25602}
        cli.guard_tools([('mc_join_server', {'address': '127.0.0.1:25602'})], ports)
        with self.assertRaises(SystemExit):
            cli.guard_tools([('mc_join_server', {'address': '127.0.0.1:25603'})], ports)
        with self.assertRaises(SystemExit):
            cli.guard_tools([('mc_connect', {'port': 9877})], ports)


class ConfigTest(unittest.TestCase):
    def test_camera_defaults(self):
        with mock.patch.dict(os.environ, {'MC_AI_E2E_CONFIG': '/nonexistent/mc-ai-e2e.toml'}):
            conf = common.load_config()['camera']
        for key in ('bridge_port', 'memory_max', 'memory_high', 'reserve_mb', 'unpark_reserve_mb',
                    'lease_idle_seconds', 'lease_wait_seconds', 'park_after_seconds', 'stop_after_seconds',
                    'park_memory_high', 'park_reclaim_step_mb'):
            self.assertIn(key, conf)
        self.assertLess(conf['park_after_seconds'], conf['stop_after_seconds'])
        self.assertGreater(common.size_mb(conf['memory_max']), common.size_mb(conf['memory_high']))


if __name__ == '__main__':
    unittest.main()
