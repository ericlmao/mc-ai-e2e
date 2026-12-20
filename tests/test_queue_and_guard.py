"""Arrival-order queues, the memory cap guard, the camera's footprint line and resume hints.
Run: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import camera, cli, common, memcap, slots  # noqa: E402


def scratch_dir():
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        patcher = mock.patch.object(common, 'runtime_dir', return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_live_waiters_in_arrival_order_and_dead_ones_dropped(self):
        common.write_json(slots.queue_dir('q') / 'late.json', {'run': 'late', 'pid': os.getpid(), 'since': 20})
        common.write_json(slots.queue_dir('q') / 'early.json', {'run': 'early', 'pid': os.getpid(), 'since': 10})
        common.write_json(slots.queue_dir('q') / 'dead.json', {'run': 'dead', 'pid': 2**22 + 7, 'since': 1})
        live = slots.queue_live('q')
        self.assertEqual([w['run'] for w in live], ['early', 'late'])
        self.assertFalse((slots.queue_dir('q') / 'dead.json').exists())
        self.assertTrue(slots.first_in_line(live, 'early'))
        self.assertFalse(slots.first_in_line(live, 'late'))
        self.assertTrue(slots.first_in_line([], 'anyone'))

    def test_camera_waiters_share_the_queue(self):
        camera.register_waiter('run-a', 'cam-a', 'p')
        self.assertEqual([(w['run'], w['label'], w['player']) for w in camera.waiters()], [('run-a', 'cam-a', 'p')])

    def test_start_lock_waits_for_an_earlier_waiter(self):
        config = {'limits': {'concurrent_starts': 1}}
        common.write_json(slots.queue_dir('start-waiters') / 'first.json',
                          {'run': 'first', 'pid': os.getpid(), 'since': 0})
        stop = threading.Event()
        messages = []
        result = {}
        t = threading.Thread(target=lambda: result.update(
            fd=slots.acquire_start(config, 'second', 'b', messages.append, stop.is_set)))
        t.start()
        t.join(1.2)
        self.assertTrue(t.is_alive(), 'jumped the queue although the lock was free')
        (slots.queue_dir('start-waiters') / 'first.json').unlink()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertIsNotNone(result['fd'])
        os.close(result['fd'])
        self.assertEqual(len(messages), 1)
        self.assertEqual(list(slots.queue_dir('start-waiters').glob('*.json')), [])


class CapGuardTest(unittest.TestCase):
    def test_parses_pressure_and_events(self):
        self.assertEqual(memcap.pressure_full_us('some avg10=0.00 avg60=0.00 avg300=1.50 total=24453322\n'
                                                 'full avg10=0.00 avg60=0.00 avg300=1.50 total=24413636\n'),
                         24413636)
        self.assertEqual(memcap.events_high('low 0\nhigh 2803\nmax 0\n'), 2803)
        self.assertIsNone(memcap.pressure_full_us(''))

    def test_throttled_needs_both_a_stall_and_a_high_event(self):
        g = memcap.CapGuard(stall_ms=250, window_s=1.0, step_mb=64)
        self.assertFalse(g.throttled(0.0, 1_000_000, 5))
        self.assertFalse(g.throttled(0.4, 1_400_000, 5))  # stalled 400 ms, but never over the cap
        g = memcap.CapGuard(stall_ms=250, window_s=1.0, step_mb=64)
        g.throttled(0.0, 0, 5)
        self.assertFalse(g.throttled(0.5, 100_000, 9))    # over the cap, but stalled only 100 ms
        g = memcap.CapGuard(stall_ms=250, window_s=1.0, step_mb=64)
        g.throttled(0.0, 0, 5)
        self.assertTrue(g.throttled(0.6, 300_000, 9))
        self.assertFalse(g.throttled(0.8, 300_100, 9))  # starts over after a raise

    def test_old_samples_leave_the_window(self):
        g = memcap.CapGuard(stall_ms=250, window_s=1.0)
        g.throttled(0.0, 0, 0)
        g.throttled(5.0, 300_000, 1)  # the first sample is 5 s old: the window holds only this one
        self.assertFalse(g.throttled(5.2, 310_000, 1))

    def test_raise_is_a_step_above_cap_and_usage(self):
        g = memcap.CapGuard(step_mb=64)
        self.assertEqual(g.raised(400 << 20, 410 << 20), 474 << 20)
        self.assertEqual(g.raised(400 << 20, 300 << 20), 464 << 20)


class OutputTest(unittest.TestCase):
    def test_camera_footprint_is_resident_plus_compressed(self):
        line = camera.format_memory({'unit_mb': 300, 'resident_mb': 156, 'unit_zswap_mb': 250,
                                     'unit_zswapped_mb': 1014, 'footprint_mb': 406})
        self.assertEqual(line, ' mem=406MB(resident 156MB + compressed 250MB holding 1014MB)')
        self.assertEqual(camera.format_memory({'resident_mb': 1364, 'unit_zswap_mb': 0, 'footprint_mb': 1364}),
                         ' mem=1364MB(resident 1364MB)')

    def test_resume_command_names_the_callers_wrapper(self):
        with mock.patch.dict(os.environ, {'MC_AI_E2E_ARGV0': 'e2e/bin/mc-ai-e2e'}):
            self.assertEqual(common.resume_command(['shot', 'r1', 'menu', '--do', 'cmd sv']),
                             "e2e/bin/mc-ai-e2e shot r1 menu --do 'cmd sv'")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('MC_AI_E2E_ARGV0', None)
            self.assertEqual(common.resume_command(['wait', 'r1']), f'{common.SCRIPT} wait r1')


class OrphanTest(unittest.TestCase):
    def test_down_of_a_run_whose_supervisor_was_killed_keeps_logs_and_drops_the_dir(self):
        with scratch_dir() as tmp:
            run_dir, evidence = Path(tmp) / 'run', Path(tmp) / 'evidence'
            (run_dir / 'server' / 'logs').mkdir(parents=True)
            (run_dir / 'server' / 'logs' / 'latest.log').write_text('server\n')
            (run_dir / 'supervisor.log').write_text('sup\n')
            final = cli.orphan_teardown(run_dir, {'run_id': 'r1', 'state': 'ready', 'evidence_dir': str(evidence)})
            self.assertEqual(final['state'], 'stopped')
            self.assertFalse(run_dir.exists())
            self.assertEqual((evidence / 'server.log').read_text(), 'server\n')
            self.assertEqual(common.read_json(evidence / 'state.json')['state'], 'stopped')


if __name__ == '__main__':
    unittest.main()
