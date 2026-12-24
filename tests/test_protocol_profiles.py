"""Exact protocol capability / local lock isolation. No bots or external connections."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from mc_ai_e2e import common, render, setup, supervisor, uds  # noqa: E402


class ProtocolProfileTest(unittest.TestCase):
    def profile(self, root):
        d = root / 'deps'; d.mkdir()
        (d / 'package.json').write_text('{"name":"prepared-test"}')
        (d / 'package-lock.json').write_text('{"lockfileVersion":3}')
        return d

    def test_default_profile_and_camera_unchanged(self):
        config = common.load_config()
        self.assertEqual(setup.players_source(config), setup.PLAYERS_SRC)
        self.assertEqual(setup.players_key(config), common.sha256(setup.PLAYERS_SRC / 'package-lock.json')[:16])
        self.assertTrue(setup.camera_compatibility(config)[0])
        config['minecraft']['version'] = '26.4'
        self.assertIn('pinned for 1.21.11', setup.camera_compatibility(config)[1])
        config['camera']['minecraft_version'] = '26.4'
        self.assertIn('still uses a stock', setup.camera_compatibility(config)[1])
        config['camera']['enabled'] = False
        self.assertEqual(setup.camera_compatibility(config), (False, 'camera disabled for this run (bot-only)'))

    def test_profile_snapshot_is_project_local_and_lock_addressed(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); d = self.profile(root)
            conf = root / common.PROJECT_CONFIG; conf.parent.mkdir(parents=True)
            conf.write_text('[players]\ndependency_dir="deps"\n')
            c = common.load_config(root)
            self.assertEqual(c['players']['dependency_dir'], str(d.resolve()))
            old = setup.players_key(c)
            (d / 'package.json').write_text('{"name":"changed-package"}')
            self.assertNotEqual(old, setup.players_key(c))
            conf.write_text('[players]\ndependency_dir="../outside"\n')
            with self.assertRaisesRegex(SystemExit, 'inside the project'):
                common.load_config(root)

    def test_custom_profile_missing_lock_refused(self):
        with tempfile.TemporaryDirectory() as t:
            c = common.load_config(); c['players']['dependency_dir'] = t
            with self.assertRaisesRegex(SystemExit, 'profile missing'):
                setup.players_key(c)

    def test_setup_bot_only_skips_camera_and_checks_version_before_paper(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(common, 'cache_home', return_value=Path(t)):
            c=common.load_config(); c['camera']['enabled']=False
            with mock.patch.object(setup, 'java_compatibility', return_value=(True, 'Java ok')), \
                 mock.patch.object(setup, 'install_players') as players, \
                 mock.patch.object(setup, 'player_compatibility', return_value=(False, '26.4 no schema')), \
                 mock.patch.object(setup, 'install_binary') as binary, \
                 mock.patch.object(setup, 'install_paper') as paper:
                with self.assertRaisesRegex(SystemExit, 'exact bot protocol unavailable'):
                    setup.setup(c)
                players.assert_called_once_with(c); binary.assert_not_called(); paper.assert_not_called()
            with mock.patch.object(setup, 'java_compatibility', return_value=(True, 'Java ok')), \
                 mock.patch.object(setup, 'install_players'), \
                 mock.patch.object(setup, 'player_compatibility', return_value=(True, 'exact schema')), \
                 mock.patch.object(setup, 'install_binary') as binary, \
                 mock.patch.object(setup, 'install_client') as client, \
                 mock.patch.object(setup, 'install_mappings') as mappings, \
                 mock.patch.object(setup, 'install_paper', return_value=(71, Path('paper.jar'), {'requested':'71','resolved_at':'now'})), \
                 mock.patch.object(setup, 'build_template', return_value=Path('template')):
                self.assertEqual(setup.setup(c)['paper_build'], 71)
                binary.assert_not_called(); client.assert_not_called(); mappings.assert_not_called()

    @contextlib.contextmanager
    def stubbed_setup(self, compatible=(True, 'exact schema')):
        """setup.setup with every download, install and server boot replaced; yields the stubs."""
        with tempfile.TemporaryDirectory() as t, contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(common, 'cache_home', return_value=Path(t)))
            stack.enter_context(mock.patch.object(setup, 'java_compatibility', return_value=(True, 'Java ok')))
            stack.enter_context(mock.patch.object(setup, 'player_compatibility', return_value=compatible))
            stack.enter_context(mock.patch.object(setup, 'install_paper', return_value=(
                1, Path('paper.jar'), {'requested': '1', 'resolved_at': 'now'})))
            stack.enter_context(mock.patch.object(setup, 'build_template', return_value=Path('template')))
            yield {name: stack.enter_context(mock.patch.object(setup, name)) for name in (
                'install_players', 'install_binary', 'fetch', 'install_mcdev', 'install_client', 'install_mappings')}

    def test_setup_leaves_out_a_camera_pinned_for_another_version(self):
        c = common.load_config(); c['minecraft']['version'] = '1.21.8'
        out = io.StringIO()
        with self.stubbed_setup() as stubs, contextlib.redirect_stdout(out):
            self.assertEqual(setup.setup(c)['paper_build'], 1)
            stubs['install_players'].assert_called_once_with(c)
            for name in ('install_binary', 'fetch', 'install_mcdev', 'install_client', 'install_mappings'):
                stubs[name].assert_not_called()
            self.assertNotIn('bin/ffmpeg', setup.ready_state(c)[1])
        self.assertIn('camera mods pinned for 1.21.11, not 1.21.8', out.getvalue())
        with self.stubbed_setup() as stubs, contextlib.redirect_stdout(io.StringIO()):
            setup.setup(common.load_config())
            stubs['install_client'].assert_called_once()

    def test_server_only_setup_installs_players_and_records_an_incompatible_version(self):
        c = common.load_config()
        with self.stubbed_setup() as stubs:
            info = setup.setup(c, quiet_if_ready=True, need_players=False)
            stubs['install_players'].assert_called_once_with(c)
            self.assertEqual(info['players_lock'], setup.players_key(c))
            self.assertEqual(info['players_modules'], str(setup.players_dir(c)))
            self.assertIsNone(info['players_problem'])
        with self.stubbed_setup(compatible=(False, 'no schema')):
            info = setup.setup(c, quiet_if_ready=True, need_players=False)
            self.assertIn('no schema', info['players_problem'])
            with self.assertRaisesRegex(SystemExit, 'no schema'):
                setup.setup(c, quiet_if_ready=True)

    def test_player_add_is_refused_when_the_bots_cannot_speak_the_version(self):
        sup = supervisor.Supervisor.__new__(supervisor.Supervisor)
        sup.state = {'state': 'ready', 'players': [], 'players_problem': 'no schema'}
        sup.spawn_bot = mock.Mock()
        with self.assertRaises(supervisor.RunFailed) as e:
            sup.ctl_player_add({'name': 'bob'}, None)
        self.assertIn('no schema', e.exception.reason)
        sup.spawn_bot.assert_not_called()

    def test_probe_that_cannot_run_is_reported(self):
        c = common.load_config()
        for error in (FileNotFoundError('node'), subprocess.TimeoutExpired('node', 30)):
            with mock.patch.object(setup, 'players_ok', return_value=True), \
                 mock.patch.object(subprocess, 'run', side_effect=error):
                ok, detail = setup.player_compatibility(c)
                self.assertFalse(ok); self.assertIn('could not run', detail)

    def test_example_profile_admits_bots(self):
        example = Path(__file__).resolve().parents[1] / 'examples' / 'experimental-26.4' / 'project.toml'
        with open(example, 'rb') as f:
            c = common.merge(common.load_config(), tomllib.load(f))
        props = render.server_overrides(c, {'server': 1, 'rcon': 2}, 'x')
        self.assertIn('white-list=false', render.render_properties('white-list=true\n', props).splitlines())

    def test_26_4_requires_java_25(self):
        c=common.load_config(); c['minecraft']['version']='26.4'
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', 'java version "21.0.1"')):
            self.assertEqual(setup.java_compatibility(c), (False, 'Java 21; requires Java 25+'))
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', 'java version "25.0.2"')):
            self.assertTrue(setup.java_compatibility(c)[0])

    def test_ipc_probe_fails_without_allocating_server(self):
        with mock.patch.object(uds.socket, 'socket', side_effect=PermissionError('denied')):
            ok, detail=uds.availability()
            self.assertFalse(ok); self.assertIn('local Unix-domain socket unavailable', detail)

    def test_node_probe_metadata_only_is_not_enough(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t); (root/'package.json').write_text('{}'); modules=root/'node_modules'
            def stub(name, js):
                d=modules/name; d.mkdir(parents=True, exist_ok=True); (d/'index.js').write_text(js)
            stub('minecraft-data', '''let f=()=>null; f.versionsByMinecraftVersion={pc:{'26.4':{version:778}}}; module.exports=f;''')
            stub('minecraft-protocol', "exports.supportedVersions=['26.4'];")
            stub('mineflayer', "exports.testedVersions=['26.4'];")
            script=setup.PLAYERS_SRC/'check-version.cjs'
            def run(): return subprocess.run(['node',str(script),str(root),'26.4'],capture_output=True,text=True)
            r=run();self.assertNotEqual(r.returncode,0);self.assertIn('no complete exact protocol',r.stdout)
            stub('minecraft-data', '''let f=()=>({version:{version:778},protocol:{},blocksArray:[{}],itemsArray:[{}]}); f.versionsByMinecraftVersion={pc:{'26.4':{version:778}}};module.exports=f;''')
            r=run();self.assertEqual(r.returncode,0);self.assertIn('native gameplay test still required',r.stdout)
            stub('mineflayer', "exports.testedVersions=['26.1'];")
            r=run();self.assertNotEqual(r.returncode,0);self.assertIn('does not declare tested version',r.stdout)

    def test_node_probe_accepts_an_unlisted_release_between_listed_ones(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); (root / 'package.json').write_text('{}')
            def stub(name, js):
                d = root / 'node_modules' / name; d.mkdir(parents=True); (d / 'index.js').write_text(js)
            # 1.21.7 has metadata only: minecraft-data answers with another release's protocol.
            stub('minecraft-data', """const pc={'1.21.6':771,'1.21.7':772,'1.21.9':773,'1.21.10':773,'1.21.11':774,'26.4':778};
                const f=v=>({version:{version:v==='1.21.7'?767:pc[v]},protocol:{},blocksArray:[{}],itemsArray:[{}]});
                f.versionsByMinecraftVersion={pc:Object.fromEntries(Object.entries(pc).map(([k,version])=>[k,{version}]))};
                module.exports=f;""")
            stub('minecraft-protocol', "exports.supportedVersions=['1.21.6','1.21.9','1.21.11'];")
            stub('mineflayer', "exports.testedVersions=['1.21.6','1.21.9','1.21.11'];")
            def run(version):
                return subprocess.run(['node', str(setup.PLAYERS_SRC / 'check-version.cjs'), str(root), version],
                                      capture_output=True, text=True)
            self.assertEqual(run('1.21.10').returncode, 0)
            r = run('1.21.7'); self.assertNotEqual(r.returncode, 0); self.assertIn('no complete exact protocol', r.stdout)
            r = run('26.4'); self.assertNotEqual(r.returncode, 0); self.assertIn('does not declare', r.stdout)
