"""Packet capture and resource reload: pure parts (capture.py), the camera's mod set and its reset.
Run: python3 -m unittest discover -s tests"""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import camera, capture, cli, common, render, setup  # noqa: E402


def scratch_dir():
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)


class OnlyListTest(unittest.TestCase):
    def test_no_names_keeps_every_packet(self):
        self.assertEqual(capture.only_list(None), [])
        self.assertEqual(capture.only_list([' , ']), [])

    def test_repeatable_and_comma_separated(self):
        self.assertEqual(capture.only_list(['InventoryS2CPacket,ClickSlotC2SPacket', ' ChatMessageC2SPacket ']),
                         ['InventoryS2CPacket', 'ClickSlotC2SPacket', 'ChatMessageC2SPacket'])

    def test_rejects_what_is_not_a_class_name(self):
        for bad in (['Inv*'], ['a b'], ['x.y']):
            with self.assertRaises(ValueError):
                capture.only_list(bad)


LOG_A = """=== Deep Packet Logger ===
Session: 2026-12-20_10-00-00
==========================================

[10:00:00.001] [S2C] GameJoinS2CPacket {entityId:1}
[10:00:00.002] [S2C] ChunkDataS2CPacket {x:0,z:0}
[10:00:00.003] [C2S] ClientStatusC2SPacket {mode:"PERFORM_RESPAWN"}
"""
LOG_B = """=== Deep Packet Logger ===
[10:00:05.000] [S2C] ChunkDataS2CPacket {x:1,z:0}
[10:00:05.001] [C2S] CommandExecutionC2SPacket {command:"say hi"}
  continued data line
"""


class CollectTest(Scratch):
    def test_joins_files_oldest_first_and_deletes_them(self):
        src = self.dir / 'packet-logger'
        src.mkdir()
        (src / 'packets_2026-12-20_10-00-05_localhost.log').write_text(LOG_B)
        (src / 'packets_2026-12-20_10-00-00_localhost.log').write_text(LOG_A)
        (src / 'other.txt').write_text('not a capture')
        r = capture.collect(src, self.dir / 'evidence' / 'flow.packets.log')
        text = (self.dir / 'evidence' / 'flow.packets.log').read_text()
        self.assertEqual(text, LOG_A + LOG_B)
        self.assertEqual(sorted(p.name for p in src.iterdir()), ['other.txt'])
        self.assertEqual((r['packets'], r['s2c'], r['c2s'], r['files']), (5, 3, 2, 2))
        self.assertEqual(r['top'][0], ['S2C ChunkDataS2CPacket', 2])
        self.assertEqual(r['size_bytes'], len(text.encode()))

    def test_names_are_translated_and_filtered(self):
        src = self.dir / 'packet-logger'
        src.mkdir()
        (src / 'packets_1_x.log').write_text(
            '=== Deep Packet Logger ===\nWorld: x\n\n'
            '[10:00:00.001] [C2S] class_9836 {}\n'
            '[10:00:00.002] [C2S] class_9449 {comp_2532:"say hi"}\n'
            '[10:00:00.003] [S2C] class_7439 {comp_763:"line one\nline two",comp_764:false}\n'
            '=== Session ended: x ===\n')
        names = {'class_9836': 'ServerboundClientTickEndPacket', 'class_9449': 'ServerboundChatCommandSignedPacket',
                 'comp_2532': 'command', 'class_7439': 'ClientboundSystemChatPacket', 'comp_763': 'content'}
        r = capture.collect(src, self.dir / 'x.packets.log', names, ['ChatCommand', 'SystemChat'])
        self.assertEqual((self.dir / 'x.packets.log').read_text(),
                         '=== Deep Packet Logger ===\nWorld: x\n\n'
                         '[10:00:00.002] [C2S] ServerboundChatCommandSignedPacket {command:"say hi"}\n'
                         '[10:00:00.003] [S2C] ClientboundSystemChatPacket {content:"line one\nline two",comp_764:false}\n'
                         '=== Session ended: x ===\n')
        self.assertEqual((r['packets'], r['names']), (2, 'mojang'))

    def test_no_files_gives_an_empty_capture(self):
        r = capture.collect(self.dir / 'missing', self.dir / 'x.packets.log')
        self.assertEqual((r['packets'], r['files'], r['size_bytes']), (0, 0, 0))

    def test_summary_line(self):
        line = capture.format_summary({'path': '/e/flow.packets.log', 'packets': 5, 's2c': 3, 'c2s': 2,
                                       'size_bytes': 400, 'seconds': 2.5,
                                       'top': [['S2C ChunkDataS2CPacket', 2], ['C2S X', 1]]})
        self.assertEqual(line, '/e/flow.packets.log: 5 packets (S2C 3, C2S 2), 400 bytes, 2.5 s\n'
                               'top: S2C ChunkDataS2CPacket 2, C2S X 1')


TINY = """v1\tofficial\tintermediary
CLASS\taij\tnet/minecraft/class_9449
FIELD\taij\tLjava/lang/String;\tb\tcomp_2532
METHOD\taij\t()Ljava/lang/String;\tb\tcomp_2532
CLASS\tabc\tnet/minecraft/class_2828
CLASS\tabc$a\tnet/minecraft/class_2828$class_2829
CLASS\tzzz\tnet/minecraft/class_1
"""
PROGUARD = """# (c) header
net.minecraft.network.protocol.game.ServerboundChatCommandSignedPacket -> aij:
    java.lang.String command -> b
    1:5:void <init>(java.lang.String) -> <init>
    java.lang.String command() -> b
net.minecraft.network.protocol.game.ServerboundMovePlayerPacket -> abc:
net.minecraft.network.protocol.game.ServerboundMovePlayerPacket$Pos -> abc$a:
"""


class NamesTest(unittest.TestCase):
    def test_joins_intermediary_and_mojang_names_on_the_obfuscated_ones(self):
        self.assertEqual(capture.build_names(TINY, PROGUARD), {
            'class_9449': 'ServerboundChatCommandSignedPacket', 'comp_2532': 'command',
            'class_2828': 'ServerboundMovePlayerPacket', 'class_2829': 'ServerboundMovePlayerPacket.Pos'})

    def test_translate_leaves_unknown_names(self):
        self.assertEqual(capture.translate('class_9449 {comp_2532:1,field_9:2} my_class_1', {'class_9449': 'P', 'comp_2532': 'c'}),
                         'P {c:1,field_9:2} my_class_1')


class PackTest(Scratch):
    def make_dir_pack(self):
        pack = self.dir / 'src-pack'
        (pack / 'assets').mkdir(parents=True)
        (pack / 'pack.mcmeta').write_text('{"pack": {"description": "x", "pack_format": 75}}')
        return pack

    def make_zip_pack(self, with_meta=True):
        path = self.dir / 'pack.zip'
        with zipfile.ZipFile(path, 'w') as z:
            if with_meta:
                z.writestr('pack.mcmeta', '{}')
            z.writestr('assets/minecraft/shaders/core/x.fsh', 'void main() {}')
        return path

    def test_directory_pack_is_copied_under_the_run_name(self):
        dest = self.dir / 'resourcepacks'
        pack_id = capture.install_pack('r-1a2b', self.make_dir_pack(), dest)
        self.assertEqual(pack_id, 'file/mc-ai-e2e-r-1a2b')
        self.assertTrue((dest / 'mc-ai-e2e-r-1a2b' / 'pack.mcmeta').is_file())

    def test_zip_replaces_an_earlier_directory_copy(self):
        dest = self.dir / 'resourcepacks'
        capture.install_pack('r-1', self.make_dir_pack(), dest)
        pack_id = capture.install_pack('r-1', self.make_zip_pack(), dest)
        self.assertEqual(pack_id, 'file/mc-ai-e2e-r-1.zip')
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ['mc-ai-e2e-r-1.zip'])

    def test_run_id_is_made_file_safe(self):
        self.assertEqual(capture.pack_name('a/b c', self.make_zip_pack()), 'mc-ai-e2e-a_b_c.zip')

    def test_rejects_what_is_not_a_pack(self):
        empty = self.dir / 'empty'
        empty.mkdir()
        bad_zip = self.dir / 'bad.zip'
        bad_zip.write_text('not a zip')
        for source in (empty, self.make_zip_pack(with_meta=False), bad_zip, self.dir / 'missing'):
            with self.assertRaises(ValueError, msg=str(source)):
                capture.check_pack(source)


CLIENT_LOG = """[10:00:00] [Render thread/INFO]: old line
[10:00:01] [Render thread/WARN]: old warning
"""
NEW_LINES = """[10:00:02] [Render thread/INFO]: Reloading ResourceManager: vanilla, file/mc-ai-e2e-r-1
[10:00:03] [Render thread/ERROR]: Failed to load shader program core/x
error: 0:3: 'foo' : undeclared identifier
[10:00:04] [Render thread/INFO]: fine again
"""


class ProblemsTest(Scratch):
    def test_reads_only_new_problem_lines_with_their_continuations(self):
        log = self.dir / 'latest.log'
        log.write_text(CLIENT_LOG)
        offset = capture.log_size(log)
        with open(log, 'a') as f:
            f.write(NEW_LINES)
        self.assertEqual(capture.problems_since(log, offset), [
            '[10:00:03] [Render thread/ERROR]: Failed to load shader program core/x',
            "error: 0:3: 'foo' : undeclared identifier"])

    def test_headless_noise_and_stack_frames_are_left_out(self):
        log = self.dir / 'latest.log'
        log.write_text('[10:00:01] [Render thread/ERROR]: Error starting SoundSystem. Turning off sounds & music\n'
                       'java.lang.IllegalStateException: no device\n\tat a.b.C.d(C.java:1)\n'
                       '[10:00:02] [Render thread/ERROR]: Reload failed\njava.lang.RuntimeException: boom\n'
                       '\tat x.Y.z(Y.java:2)\n\t... 4 more\n')
        self.assertEqual(capture.problems_since(log, 0), ['[10:00:02] [Render thread/ERROR]: Reload failed',
                                                          'java.lang.RuntimeException: boom'])

    def test_pack_summary_folds_mod_packs(self):
        self.assertEqual(capture.pack_summary(['vanilla', 'fabric-api', 'debugbridge', 'file/mc-ai-e2e-r.zip']),
                         'vanilla, file/mc-ai-e2e-r.zip (+2 mod packs)')

    def test_a_restarted_log_is_read_from_its_start(self):
        log = self.dir / 'latest.log'
        log.write_text(NEW_LINES)
        self.assertEqual(len(capture.problems_since(log, 10_000)), 2)

    def test_missing_log(self):
        self.assertEqual(capture.log_size(self.dir / 'none.log'), 0)
        self.assertEqual(capture.problems_since(self.dir / 'none.log', 0), [])


class CameraModsTest(Scratch):
    def test_every_camera_mod_is_pinned_with_a_sha256(self):
        config = common.load_config()
        for name in setup.CAMERA_MODS:
            tool = config['tools'][name]
            self.assertTrue(tool['url'].startswith('https://cdn.modrinth.com/'), name)
            self.assertRegex(tool['sha256'], r'^[0-9a-f]{64}$', name)

    def test_jar_names_are_unquoted(self):
        config = {'tools': {'packet_logger': {'url': 'https://x/y/packet-logger-1.2.3%2Bmc1.21.11.jar'}}}
        with mock.patch.object(common, 'cache_home', return_value=self.dir):
            self.assertEqual(setup.mod_jar(config, 'packet_logger'), self.dir / 'mods' / 'packet-logger-1.2.3+mc1.21.11.jar')

    def test_logger_config_starts_with_logging_off(self):
        conf = json.loads(render.render_packet_logger())
        self.assertEqual((conf['logPackets'], conf['logMode'], conf['selectedS2CPackets']), (False, 'FILE', []))

    def test_clear_extras_removes_only_lease_leftovers(self):
        with mock.patch.object(camera, 'home', return_value=self.dir):
            logs, packs = camera.packet_log_dir(), camera.packs_dir()
            logs.mkdir(parents=True)
            (packs / 'mc-ai-e2e-r-1').mkdir(parents=True)
            (packs / 'mc-ai-e2e-r-2.zip').write_text('z')
            (packs / 'someone-else.zip').write_text('z')
            (logs / 'packets_1_x.log').write_text('x')
            camera.clear_extras()
            self.assertEqual([p.name for p in packs.iterdir()], ['someone-else.zip'])
            self.assertEqual(list(logs.iterdir()), [])

    def test_clear_packet_logs_keeps_the_run_pack(self):
        with mock.patch.object(camera, 'home', return_value=self.dir):
            camera.packet_log_dir().mkdir(parents=True)
            camera.packs_dir().mkdir(parents=True)
            (camera.packet_log_dir() / 'packets_1_x.log').write_text('x')
            (camera.packs_dir() / 'mc-ai-e2e-r-1.zip').write_text('z')
            camera.clear_packet_logs()
            self.assertEqual(list(camera.packet_log_dir().iterdir()), [])
            self.assertEqual([p.name for p in camera.packs_dir().iterdir()], ['mc-ai-e2e-r-1.zip'])

    def test_reset_script_targets_only_run_packs(self):
        code = camera.RESET.replace('PREFIX', camera.PACK_PREFIX)
        self.assertIn("startsWith('file/mc-ai-e2e-')", code)
        self.assertIn("setBoolean(", code)

    def test_mappings_live_in_the_cache(self):
        config = common.load_config()
        with mock.patch.object(common, 'cache_home', return_value=self.dir):
            self.assertEqual(setup.client_mappings(config), self.dir / 'mappings' / f'{config["minecraft"]["version"]}-client.txt')
            self.assertIsNone(capture.load_names(config))  # nothing installed: captures keep intermediary names


class ParserTest(unittest.TestCase):
    def test_packets_and_reload_parse(self):
        a = cli.parser().parse_args(['packets', 'R', 'start', 'flow', '--only', 'InventoryS2CPacket', '--only', 'Click'])
        self.assertEqual((a.action, a.name, a.only), ('start', 'flow', ['InventoryS2CPacket', 'Click']))
        a = cli.parser().parse_args(['reload', 'R', '--pack', 'build/pack.zip', '--json'])
        self.assertEqual((a.pack, a.json, a.timeout), ('build/pack.zip', True, 120))

    def test_groovy_scripts_exist(self):
        for name in ('packets', 'reload'):
            text = (common.LIB_DIR / 'groovy' / f'{name}.groovy').read_text()
            self.assertTrue(re.search(r'return J\(', text), name)


if __name__ == '__main__':
    unittest.main()
