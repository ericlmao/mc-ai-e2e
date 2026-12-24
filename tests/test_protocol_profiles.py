"""Exact protocol capability / local lock isolation. No bots or external connections."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from mc_ai_e2e import cli, common, lease, render, setup, supervisor, uds  # noqa: E402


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
        # A project's list replaces the tuned JVM flags, and slots are shared by the whole host.
        self.assertEqual(c['paper']['jvm_args'], common.load_config()['paper']['jvm_args'])
        self.assertEqual(c['limits'], common.load_config()['limits'])

    def test_java_minimum_published_by_papermc_applies(self):
        c = common.load_config(); c['minecraft']['version'] = '26.4.1'
        answers = {
            '/versions/26.4.1/builds/latest': {'id': 3, 'downloads': {'server:default': {
                'url': 'https://x/paper.jar', 'checksums': {'sha256': 'abc'}}}},
            '/versions/26.4.1': {'version': {'java': {'version': {'minimum': 25}}}}}
        def urlopen(request, timeout):
            body = next(v for k, v in answers.items() if request.full_url.endswith(k))
            return contextlib.closing(io.BytesIO(json.dumps(body).encode()))
        java = subprocess.CompletedProcess([], 0, '', 'java version "21.0.1"')
        with tempfile.TemporaryDirectory() as t, mock.patch.object(common, 'cache_home', return_value=Path(t)), \
             mock.patch.object(setup.urllib.request, 'urlopen', side_effect=urlopen), \
             mock.patch.object(setup, 'fetch', side_effect=lambda url, dest, *a: dest.write_text('') if dest.name.startswith('paper-') else None), \
             mock.patch.object(setup, 'install_players'), \
             mock.patch.object(setup, 'player_compatibility', return_value=(True, 'ok')), \
             mock.patch.object(setup, 'build_template') as template, \
             mock.patch.object(setup.subprocess, 'run', return_value=java):
            setup.paper_dir(c).mkdir(parents=True)
            self.assertTrue(setup.java_compatibility(c)[0])  # nothing recorded yet
            with self.assertRaisesRegex(SystemExit, r'Paper 26\.4\.1: Java 21; requires Java 25\+'):
                setup.setup(c, quiet_if_ready=True)
            template.assert_not_called()
            self.assertEqual(common.read_json(setup.resolved_path(c))['java_minimum'], 25)
            self.assertFalse(setup.java_compatibility(c)[0])  # a warm cache needs no network to refuse
            with mock.patch.object(setup.urllib.request, 'urlopen', side_effect=OSError('offline')):
                self.assertIsNone(setup.published_java_minimum(c))

    def test_camera_pins_follow_the_base_configuration(self):
        text = common.BASE_CONFIG.read_text().replace('version = "1.21.11"', 'version = "1.21.12"')
        with tempfile.TemporaryDirectory() as t:
            bumped = Path(t) / 'base.toml'; bumped.write_text(text)
            with mock.patch.object(common, 'BASE_CONFIG', bumped):
                c = common.load_config()
                self.assertEqual(setup.camera_compatibility(c), (True, 'camera explicitly configured for 1.21.12'))
                c['minecraft']['version'] = c['camera']['minecraft_version'] = '1.21.13'
                self.assertIn('stock 1.21.12 mod pin', setup.camera_compatibility(c)[1])

    def test_host_level_profile_is_ignored_outside_a_project(self):
        with tempfile.TemporaryDirectory() as t:
            host = Path(t) / 'config.toml'; host.write_text('[players]\ndependency_dir = "e2e/deps"\n')
            with mock.patch.dict(os.environ, {'MC_AI_E2E_CONFIG': str(host)}):
                self.assertEqual(setup.players_source(common.load_config()), setup.PLAYERS_SRC)
                self.assertEqual(common.load_config(t)['players']['dependency_dir'],
                                 str((Path(t) / 'e2e/deps').resolve()))

    def doctor(self, config, home):
        out = io.StringIO()
        with mock.patch.object(common, 'cache_home', return_value=home), \
             mock.patch.object(common, 'runtime_dir', return_value=home), \
             mock.patch.object(cli, 'project_config', return_value=config), \
             mock.patch.object(cli, 'systemd_user_ok', return_value=False), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_doctor(argparse.Namespace()), 1)
        return out.getvalue()

    def test_doctor_reports_a_missing_profile_and_probes_once(self):
        with tempfile.TemporaryDirectory() as t:
            c = common.load_config(); c['players']['dependency_dir'] = str(Path(t) / 'absent')
            text = self.doctor(c, Path(t))
            self.assertIn('FAIL bot dependency profile: setup: bot dependency profile missing', text)
            self.assertIn('node >= 20', text)
            c['players']['dependency_dir'] = ''
            with mock.patch.object(setup, 'players_ok', return_value=True), \
                 mock.patch.object(setup, 'player_compatibility', return_value=(False, 'no schema')) as probe:
                self.assertIn('FAIL exact bot protocol: no schema', self.doctor(c, Path(t)))
                probe.assert_called_once()

    def test_profile_with_local_dependencies_is_refused(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(common, 'cache_home', return_value=Path(t) / 'home'):
            d = self.profile(Path(t))
            (d / 'package-lock.json').write_text(json.dumps({'packages': {
                '': {}, 'node_modules/a': {'resolved': 'https://registry.npmjs.org/a/-/a-1.0.0.tgz'},
                'node_modules/b': {'resolved': 'file:vendor/b-1.0.0.tgz'},
                'node_modules/@s/c': {'resolved': 'vendor/c', 'link': True}}}))
            c = common.load_config(); c['players']['dependency_dir'] = str(d)
            with mock.patch.object(setup.subprocess, 'run') as npm, \
                 self.assertRaisesRegex(SystemExit, r'local dependencies \(@s/c, b\)'):
                setup.install_players(c)
            npm.assert_not_called()
        self.assertEqual(setup.local_dependencies(setup.PLAYERS_SRC), [])
        self.assertEqual(setup.local_dependencies(
            Path(__file__).resolve().parents[1] / 'examples' / 'experimental-26.4' / 'players'), [])

    def test_lease_refuses_a_disabled_camera(self):
        c = common.load_config(); c['camera']['enabled'] = False
        held = lease.CameraLease.__new__(lease.CameraLease)
        held.sup = types.SimpleNamespace(config=c)
        with self.assertRaises(supervisor.RunFailed) as e:
            held.on('e2e_tester')
        self.assertIn('camera disabled', e.exception.reason)

    def test_min_java_raises_the_java_requirement(self):
        c=common.load_config(); c['paper']['min_java']=25
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', 'java version "21.0.1"')):
            self.assertEqual(setup.java_compatibility(c), (False, 'Java 21; requires Java 25+'))
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', 'java version "25.0.2"')):
            self.assertTrue(setup.java_compatibility(c)[0])

    def test_ipc_probe_fails_without_allocating_server(self):
        with tempfile.TemporaryDirectory() as t:
            runs = Path(t) / 'runs'
            with mock.patch.object(uds.socket, 'socket', side_effect=PermissionError('denied')):
                ok, detail=uds.availability(runs)
                self.assertFalse(ok); self.assertIn('local Unix-domain socket unavailable', detail)
            self.assertEqual(list(runs.iterdir()), [])

    def test_ipc_probe_binds_where_a_run_does(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(uds.availability(Path(t) / 'runs'), (True, 'local Unix-domain socket available'))
            self.assertEqual(list((Path(t) / 'runs').iterdir()), [])
            ok, detail = uds.availability(Path(t) / ('x' * 100))  # over the AF_UNIX path limit
            self.assertFalse(ok); self.assertIn('too long', detail)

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
