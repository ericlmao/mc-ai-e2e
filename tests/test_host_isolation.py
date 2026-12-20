"""Host setup: the template boot's heap, a cache home that is a checkout, and the one camera of a
host found from any cache home. Run: python3 -m unittest discover -s tests"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import camera, common, setup  # noqa: E402


def scratch_dir():
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


class TemplateHeapTest(unittest.TestCase):
    def test_the_template_boot_gets_the_larger_heap(self):
        self.assertEqual(setup.template_heap({'heap': '448M', 'template_heap': '1G'}), '1G')
        self.assertEqual(setup.template_heap({'heap': '2G', 'template_heap': '1G'}), '2G')
        self.assertEqual(setup.template_heap({'heap': '448M'}), '448M')

    def test_the_default_template_heap_is_above_the_run_heap(self):
        paper = common.load_config()['paper']
        self.assertGreater(common.size_mb(paper['template_heap']), common.size_mb(paper['heap']))


class CacheHomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_an_empty_or_installed_cache_is_fine(self):
        self.assertIsNone(common.cache_home_problem(self.home))
        (self.home / 'bin').mkdir()
        (self.home / 'bin' / 'portablemc').write_text('')
        self.assertIsNone(common.cache_home_problem(self.home))

    def test_a_checkout_is_refused(self):
        for marker in ('.git', 'bin/mc-ai-e2e', 'lib/mc_ai_e2e'):
            with self.subTest(marker=marker), scratch_dir() as d:
                (Path(d) / marker).parent.mkdir(parents=True, exist_ok=True)
                (Path(d) / marker).mkdir()
                self.assertIn(marker, common.cache_home_problem(d))

    def test_setup_stops_before_writing_into_a_checkout(self):
        (self.home / '.git').mkdir()
        with mock.patch.object(common, 'cache_home', return_value=self.home):
            with self.assertRaises(SystemExit) as e:
                setup.setup(common.load_config())
        self.assertIn('source checkout', str(e.exception))
        self.assertFalse((self.home / '.setup.lock').exists())


class CameraHomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.runtime, self.mine, self.other = root / 'run', root / 'mine', root / 'other' / 'camera'
        for d in (self.runtime, self.mine, self.other):
            d.mkdir(parents=True)
        for name, value in (('runtime_dir', self.runtime), ('cache_home', self.mine)):
            patcher = mock.patch.object(common, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def point(self, alive):
        common.write_json(camera.pointer_path(), {'home': str(self.other), 'pid': 4242})
        return mock.patch.object(camera, 'is_camera_pid', return_value=alive)

    def test_without_a_running_camera_the_own_home_is_used(self):
        self.assertEqual(camera.home(), self.mine / 'camera')

    def test_a_running_camera_of_another_cache_home_is_followed(self):
        with self.point(alive=True):
            self.assertEqual(camera.home(), self.other)
            self.assertEqual(camera.control_path(), self.other / 'camera.sock')
            self.assertEqual(camera.packs_dir(), self.other / 'client' / 'resourcepacks')

    def test_a_stale_pointer_is_ignored(self):
        with self.point(alive=False):
            self.assertEqual(camera.home(), self.mine / 'camera')

    def test_the_camera_publishes_its_own_home_and_removes_only_its_pointer(self):
        own = self.mine / 'camera'
        own.mkdir()
        common.write_json(own / 'config.json', common.load_config())
        cam = camera.Camera()
        self.assertEqual(cam.dir, own)
        self.assertEqual(common.read_json(camera.pointer_path()), {'home': str(own.resolve()), 'pid': os.getpid()})
        camera.unpublish()
        self.assertFalse(camera.pointer_path().exists())
        common.write_json(camera.pointer_path(), {'home': str(self.other), 'pid': 1})
        camera.unpublish()  # another camera's pointer stays
        self.assertTrue(camera.pointer_path().exists())

    def test_a_pointer_without_a_home_is_ignored(self):
        common.write_json(camera.pointer_path(), {'pid': 4242})
        with mock.patch.object(camera, 'is_camera_pid', return_value=True):
            self.assertEqual(camera.home(), self.mine / 'camera')

    def test_launch_writes_its_request_into_its_own_home(self):
        with self.point(alive=True), mock.patch.object(camera.subprocess, 'run'):
            camera.launch_unit(common.load_config(), 'e2e_tester')
        self.assertTrue((self.mine / 'camera' / 'request.json').is_file())
        self.assertFalse((self.other / 'request.json').exists())

    def test_up_refuses_a_checkout_before_writing(self):
        from mc_ai_e2e import cli
        (self.mine / '.git').mkdir()
        with self.assertRaises(SystemExit) as e, mock.patch('sys.stderr'):
            cli.main(['up', '--no-client'])
        self.assertEqual(e.exception.code, 1)
        self.assertEqual(sorted(p.name for p in self.mine.iterdir()), ['.git'])

    def test_only_a_camera_process_counts(self):
        self.assertFalse(camera.is_camera_pid(os.getpid()))
        self.assertFalse(camera.is_camera_pid(None))


if __name__ == '__main__':
    unittest.main()
