"""Pure-logic tests for mc-ai-e2e. Run: python3 -m unittest discover -s tests"""
import os
import shutil
import subprocess
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import cli, client, common, manifest, memcap, rcon, render, setup, slots, supervisor, uds  # noqa: E402


def scratch_dir():
    """A temporary dir on disk (never /tmp, which is RAM-backed on the dev host)."""
    base = Path.home() / '.cache' / 'mc-ai-e2e-tests'
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=base)



def base_config():
    with mock.patch.dict(os.environ, {'MC_AI_E2E_CONFIG': '/nonexistent/mc-ai-e2e.toml'}):
        return common.load_config()


class RconFramingTest(unittest.TestCase):
    def test_encode_layout(self):
        packet = rcon.encode(7, rcon.COMMAND, 'list')
        length, request_id, kind = struct.unpack('<iii', packet[:12])
        self.assertEqual(length, len(packet) - 4)
        self.assertEqual((request_id, kind), (7, 2))
        self.assertEqual(packet[12:], b'list\x00\x00')

    def test_round_trip_utf8(self):
        packet = rcon.encode(3, rcon.LOGIN, 'päss')
        self.assertEqual(rcon.decode(packet[4:]), (3, 3, 'päss'))

    def test_short_packet_rejected(self):
        with self.assertRaises(rcon.RconError):
            rcon.decode(b'\x00' * 9)

    def test_command_against_fake_server(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port = server.getsockname()[1]

        def serve():
            conn, _ = server.accept()
            with conn:
                rid, _, body = rcon.read_packet(conn)
                conn.sendall(rcon.encode(rid if body == 'pw' else -1, 2, ''))
                rid, _, body = rcon.read_packet(conn)
                conn.sendall(rcon.encode(rid, 0, f'§aran {body}'))
        t = threading.Thread(target=serve)
        t.start()
        reply = rcon.command(port, 'pw', 'say hi')
        t.join()
        server.close()
        self.assertEqual(common.strip_colours(reply), 'ran say hi')

    def test_connection_reuses_one_login(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port, logins = server.getsockname()[1], []

        def serve():
            conn, _ = server.accept()
            with conn:
                rid, _, body = rcon.read_packet(conn)
                logins.append(body)
                conn.sendall(rcon.encode(rid, 2, ''))
                for _ in range(2):
                    rid, _, body = rcon.read_packet(conn)
                    conn.sendall(rcon.encode(rid, 0, f'ran {body}'))
        t = threading.Thread(target=serve)
        t.start()
        connection = rcon.Connection(port, 'pw')
        self.assertEqual([connection.command('a'), connection.command('b')], ['ran a', 'ran b'])
        connection.close()
        t.join()
        server.close()
        self.assertEqual(logins, ['pw'])


class AdmissionTest(unittest.TestCase):
    STAT = 'anon 1\nactive_file 1073741824\ninactive_file 1073741824\n'

    def test_admits_with_headroom(self):
        # current 4 GiB, 2 GiB file -> non-file 2 GiB; + 2600 MiB = 4648 MiB <= 8192 - 768
        ok, why = slots.admission_from(4 * 2**30, str(8 * 2**30), self.STAT, 2600, 768)
        self.assertTrue(ok, why)

    def test_denies_without_headroom(self):
        # non-file 5 GiB + 2600 MiB = 7720 MiB > 7424 MiB
        ok, _ = slots.admission_from(7 * 2**30, str(8 * 2**30), self.STAT, 2600, 768)
        self.assertFalse(ok)

    def test_boundary_is_inclusive(self):
        current = 2 * 2**30 + (8192 - 768 - 2600) * 2**20  # file + exactly the allowed non-file
        ok, _ = slots.admission_from(current, str(8 * 2**30), self.STAT, 2600, 768)
        self.assertTrue(ok)
        ok, _ = slots.admission_from(current + 1, str(8 * 2**30), self.STAT, 2600, 768)
        self.assertFalse(ok)

    def test_high_max_denies(self):
        self.assertFalse(slots.admission_from(0, 'max\n', self.STAT, 1, 1)[0])

    def test_meminfo_fallback(self):
        self.assertEqual(slots.meminfo_available_mb('MemTotal: 1 kB\nMemAvailable:  2097152 kB\n'), 2048)

    def test_missing_cgroup_falls_back_to_meminfo(self):
        config = base_config()
        config['limits']['agents_cgroup'] = '/nonexistent/cgroup'
        ok, why = slots.admission(config)
        self.assertIn('MemAvailable', why)


class PortPlanTest(unittest.TestCase):
    def test_ports_follow_slot(self):
        config = base_config()
        self.assertEqual(slots.ports(config, 0), {'server': 25600, 'rcon': 25700})
        self.assertEqual(slots.ports(config, 1), {'server': 25601, 'rcon': 25701})

    def test_camera_bridge_port_is_one_the_mod_binds(self):
        self.assertTrue(9876 <= base_config()['camera']['bridge_port'] <= 9886)

    def test_port_probe(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            s.listen(1)
            port = s.getsockname()[1]
            self.assertFalse(slots.port_free(port))
            self.assertTrue(slots.port_open(port))


class RenderTest(unittest.TestCase):
    def test_properties_replace_and_append(self):
        base = '#comment\nserver-port=25565\nmotd=x\nlevel-type=minecraft\\:normal\n'
        out = render.render_properties(base, {'server-port': '25601', 'level-type': 'minecraft\\:flat',
                                              'enable-rcon': 'true'})
        self.assertEqual(out, '#comment\nserver-port=25601\nmotd=x\nlevel-type=minecraft\\:flat\n'
                              'enable-rcon=true\n')

    def test_server_overrides_force_ports_and_loopback(self):
        config = base_config()
        config['server_properties']['server-ip'] = '0.0.0.0'
        props = render.server_overrides(config, {'server': 25601, 'rcon': 25701, 'bridge': 9877}, 'pw')
        self.assertEqual(props['server-ip'], '127.0.0.1')
        self.assertEqual((props['server-port'], props['rcon.port'], props['rcon.password']),
                         ('25601', '25701', 'pw'))
        self.assertEqual(props['online-mode'], 'false')

    def test_options(self):
        self.assertEqual(render.render_options({'maxFps': '10', 'renderClouds': '"false"'}),
                         'maxFps:10\nrenderClouds:"false"\n')

    def test_base_options_omit_ignored_graphics_mode(self):
        self.assertNotIn('graphicsMode', base_config()['client']['options'])

    def test_bukkit_and_bridge(self):
        self.assertEqual(render.render_bukkit_settings({'allow-end': False}), 'settings:\n  allow-end: false\n')
        self.assertIn('"port": 9877', render.render_debugbridge(9877))
        self.assertIn('"web_ui_enabled": false', render.render_debugbridge(9877))


class ConfigTest(unittest.TestCase):
    def test_merge_is_deep(self):
        base = {'limits': {'slots': 2, 'margin_mb': 768}, 'x': [1]}
        out = common.merge(base, {'limits': {'slots': 1}, 'x': [2]})
        self.assertEqual(out, {'limits': {'slots': 1, 'margin_mb': 768}, 'x': [2]})
        self.assertEqual(base['limits']['slots'], 2)

    def test_override_file(self):
        with scratch_dir() as d:
            path = Path(d) / 'config.toml'
            path.write_text('[limits]\nidle_timeout_minutes = 1\n')
            with mock.patch.dict(os.environ, {'MC_AI_E2E_CONFIG': str(path)}):
                config = common.load_config()
        self.assertEqual(config['limits']['idle_timeout_minutes'], 1)
        self.assertEqual(config['limits']['slots'], 6)

    def test_project_layer_between_base_and_host(self):
        with scratch_dir() as d:
            project = Path(d) / 'proj'
            (project / 'e2e' / 'env').mkdir(parents=True)
            (project / 'e2e' / 'env' / 'project.toml').write_text(
                '[project]\nmodule_prefix = ":plugins:"\n[limits]\nslots = 1\nidle_timeout_minutes = 5\n')
            host = Path(d) / 'host.toml'
            host.write_text('[limits]\nidle_timeout_minutes = 1\n')
            with mock.patch.dict(os.environ, {'MC_AI_E2E_CONFIG': str(host)}):
                config = common.load_config(project)
                bare = common.load_config()
        self.assertEqual((config['limits']['slots'], config['limits']['idle_timeout_minutes']), (1, 1))
        self.assertEqual(config['project']['module_prefix'], ':plugins:')
        self.assertEqual((bare['limits']['slots'], bare['project']['module_prefix']), (6, ''))

    def test_project_root_order(self):
        with scratch_dir() as d, mock.patch.object(common, 'project_option', None):
            a, b = Path(d) / 'a', Path(d) / 'b'
            a.mkdir()
            b.mkdir()
            with mock.patch.dict(os.environ, {'MC_AI_E2E_PROJECT': str(a)}):
                common.project_option = str(b)
                self.assertEqual(common.project_root(), a.resolve())
            env = {k: v for k, v in os.environ.items() if k != 'MC_AI_E2E_PROJECT'}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(common.project_root(), b.resolve())
                common.project_option = None
                with mock.patch.object(common, 'git_toplevel', lambda cwd=None: None):
                    self.assertIsNone(common.project_root(required=False))
                    with self.assertRaises(common.NoProject):
                        common.project_root()
                common.project_option = str(Path(d) / 'missing')
                with self.assertRaises(common.NoProject):
                    common.project_root()

    def test_sizes(self):
        self.assertEqual(common.size_mb('3500M'), 3500)
        self.assertEqual(common.size_mb('1G'), 1024)
        self.assertEqual(common.size_mb('2048K'), 2)


class ToolGuardTest(unittest.TestCase):
    PORTS = {'server': 25601, 'rcon': 25701, 'bridge': 9877}

    def test_parse_and_implicit_connect(self):
        pairs = cli.guard_tools(cli.parse_tools(['mc_snapshot', 'mc_run_command', '{"command":"say a"}']),
                                self.PORTS)
        self.assertEqual(pairs, [('mc_connect', {'port': 9877}), ('mc_snapshot', {}),
                                 ('mc_run_command', {'command': 'say a'})])

    def test_rejects_foreign_targets(self):
        for pairs in ([('mc_connect', {'port': 9876})],
                      [('mc_join_server', {'address': 'play.example.net'})],
                      [('mc_join_server', {'address': '127.0.0.1:25600'})]):
            with self.assertRaises(SystemExit):
                cli.guard_tools(pairs, self.PORTS)
        cli.guard_tools([('mc_join_server', {'address': 'localhost:25601'})], self.PORTS)

    def test_phase_seconds(self):
        t = {'created': 0, 'queued': 1, 'starting-server': 3, 'waiting-camera': 13, 'ready': 40}
        self.assertEqual(cli.phase_seconds(t), {'created': 1, 'queued': 2, 'starting-server': 10,
                                                'waiting-camera': 27, 'total': 40})


class ManifestTest(unittest.TestCase):
    P = ':plugins:'

    def test_key_mapping(self):
        self.assertEqual(manifest.key_for(':plugins:shop:shop-server', self.P), 'shop-shop-server')
        self.assertEqual(manifest.key_for(':plugins:exampleshop', ':plugins'), 'exampleshop')
        self.assertEqual(manifest.path_for(':plugins:exampleshop', 'm', self.P).name, 'exampleshop.toml')
        for bad in ('plugins:x', ':other:x', ':plugins', ':plugins:a/b', ''):
            with self.assertRaises(manifest.ManifestError):
                manifest.key_for(bad, self.P)

    def test_key_mapping_without_prefix(self):
        self.assertEqual(manifest.key_for(':factions:core'), 'factions-core')
        self.assertEqual(manifest.key_for(':core'), 'core')
        for bad in ('core', ':', ':a/b', ''):
            with self.assertRaises(manifest.ManifestError):
                manifest.key_for(bad)
        with self.assertRaises(manifest.ManifestError):
            manifest.normal_prefix('plugins')

    def test_product_dir_follows_the_prefix(self):
        self.assertEqual(manifest.product_dir(':plugins:shop:shop-server', '/r', self.P),
                         Path('/r/plugins/shop'))
        self.assertEqual(manifest.product_dir(':factions:core', '/r'), Path('/r/factions'))

    def test_parse_full(self):
        m = manifest.parse({'jar': 'A.jar', 'plugin': 'A', 'overlay': 'e2e/fixtures/a',
                            'ready_commands': ['say hi'],
                            'companion': [{'module': ':plugins:b', 'jar': 'B.jar'}],
                            'download': [{'name': 'Dep', 'url': 'https://x/d.jar', 'sha256': 'a' * 64}]},
                           ':plugins:a')
        self.assertEqual(m['companion'], [{'module': ':plugins:b', 'jar': 'B.jar', 'plugin': None, 'sources': None}])
        self.assertEqual(m['download'][0]['plugin'], 'Dep')
        self.assertEqual(manifest.required_plugins(m), ['A', 'Dep'])

    def test_parse_minimal_and_errors(self):
        self.assertEqual(manifest.parse({'jar': 'A.jar'}, ':plugins:a')['download'], [])
        for data in ({}, {'jar': 'a/A.jar'}, {'jar': 'A.zip'}, {'jar': 'A.jar', 'extra': 1},
                     {'jar': 'A.jar', 'module': ':plugins:b'}, {'jar': 'A.jar', 'ready_commands': 'x'},
                     {'jar': 'A.jar', 'download': [{'name': 'D', 'url': 'https://x', 'sha256': 'abc'}]},
                     {'jar': 'A.jar', 'download': [{'name': 'D', 'url': 'http://x', 'sha256': 'a' * 64}]},
                     {'jar': 'A.jar', 'companion': [{'module': 'b', 'jar': 'B.jar'}]},
                     {'jar': 'A.jar', 'companion': [{'module': ':other:b', 'jar': 'B.jar'}]},
                     {'jar': 'A.jar', 'sources': 'plugins/a'}, {'jar': 'A.jar', 'sources': []},
                     {'jar': 'A.jar', 'sources': ['/abs']}):
            with self.assertRaises(manifest.ManifestError, msg=data):
                manifest.parse(data, ':plugins:a', prefix=self.P)

    def test_sources_parse(self):
        m = manifest.parse({'jar': 'A.jar', 'sources': ['a', 'lib/b'],
                            'companion': [{'module': ':b', 'jar': 'B.jar', 'sources': ['b']}]}, ':a')
        self.assertEqual((m['sources'], m['companion'][0]['sources']), (['a', 'lib/b'], ['b']))

    @unittest.skipUnless(os.environ.get('MC_AI_E2E_PROJECT'), 'set MC_AI_E2E_PROJECT to check a project')
    def test_project_manifests_parse(self):
        project = Path(os.environ['MC_AI_E2E_PROJECT'])
        prefix = common.load_config(project).get('project', {}).get('module_prefix', '')
        paths = list((project / manifest.MODULES_DIR).glob('*.toml'))
        self.assertTrue(paths)
        for path in paths:
            with open(path, 'rb') as f:
                data = manifest.tomllib.load(f)
            self.assertEqual(manifest.key_for(data['module'], prefix) + '.toml', path.name)
            m = manifest.parse(data, data['module'], str(path), prefix)
            if m['overlay']:
                self.assertTrue((project / m['overlay']).is_dir(), m['overlay'])

    def test_missing_and_stale_jar_name_the_task(self):
        with scratch_dir() as d:
            root = Path(d)
            src = root / 'plugins' / 'shop' / 'shop-server' / 'src' / 'A.java'
            src.parent.mkdir(parents=True)
            src.write_text('class A {}')
            (root / 'plugins' / 'shop' / 'shop-server' / 'build').mkdir()
            with self.assertRaisesRegex(manifest.ManifestError, r':plugins:shop:shop-server:shadowJar'):
                manifest.built_jar(':plugins:shop:shop-server', 'Shop.jar', root, self.P)
            jar = root / 'build' / 'libs' / 'Shop.jar'
            jar.parent.mkdir(parents=True)
            jar.write_bytes(b'jar')
            os.utime(src, (jar.stat().st_mtime - 10,) * 2)
            self.assertEqual(manifest.built_jar(':plugins:shop:shop-server', 'Shop.jar', root, self.P), jar)
            sibling = root / 'plugins' / 'shop' / 'shop-api' / 'B.java'  # shaded sibling changed
            sibling.parent.mkdir(parents=True)
            sibling.write_text('class B {}')
            os.utime(sibling, (jar.stat().st_mtime + 10,) * 2)
            with self.assertRaisesRegex(manifest.ManifestError, r'older than plugins/shop/shop-api/B.java'):
                manifest.built_jar(':plugins:shop:shop-server', 'Shop.jar', root, self.P)
            # sources replace the product directory; a missing one contributes nothing
            self.assertEqual(manifest.built_jar(':plugins:shop:shop-server', 'Shop.jar', root, self.P,
                                                ['plugins/shop/shop-server', 'gone']), jar)
            with self.assertRaisesRegex(manifest.ManifestError, r'older than plugins/shop/shop-api/B.java'):
                manifest.built_jar(':plugins:shop:shop-server', 'Shop.jar', root, self.P,
                                   ['plugins/shop/shop-api/B.java'])

    def test_missing_derived_source_dir_is_not_an_error(self):
        with scratch_dir() as d:
            jar = Path(d) / 'build' / 'libs' / 'A.jar'
            jar.parent.mkdir(parents=True)
            jar.write_bytes(b'jar')
            self.assertEqual(manifest.built_jar(':a:b', 'A.jar', d), jar)


class PluginNameTest(unittest.TestCase):
    def test_reads_paper_then_bukkit_descriptor(self):
        import zipfile
        with scratch_dir() as d:
            jar = Path(d) / 'p.jar'
            with zipfile.ZipFile(jar, 'w') as z:
                z.writestr('plugin.yml', "main: x.Y\nname: 'PlayerPoints'\nversion: 1\n")
            self.assertEqual(manifest.plugin_name(jar), 'PlayerPoints')
            with zipfile.ZipFile(jar, 'a') as z:
                z.writestr('paper-plugin.yml', 'name: ExamplePlugin\n')
            self.assertEqual(manifest.plugin_name(jar), 'ExamplePlugin')
            jar.write_bytes(b'PK broken')
            self.assertIsNone(manifest.plugin_name(jar))

    def test_build_commit_from_the_jar_manifest(self):
        import zipfile
        with scratch_dir() as d:
            jar = Path(d) / 'p.jar'
            with zipfile.ZipFile(jar, 'w') as z:
                z.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0\r\nBuild-Commit: fc131c51\r\n')
            self.assertEqual(manifest.build_commit(jar), 'fc131c51')
            with zipfile.ZipFile(jar, 'w') as z:
                z.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0\n')
            self.assertIsNone(manifest.build_commit(jar))
            self.assertIsNone(manifest.build_commit(Path(d) / 'missing.jar'))


class BridgeFramingTest(unittest.TestCase):
    def test_encode_and_split_lines(self):
        line = uds.encode({'calls': [{'name': 'mc_snapshot', 'arguments': {}}]})
        self.assertTrue(line.endswith(b'\n') and line.count(b'\n') == 1)
        messages, rest = uds.decode_lines(line + uds.encode({'ok': True}) + b'{"partial"')
        self.assertEqual(messages, [{'calls': [{'name': 'mc_snapshot', 'arguments': {}}]}, {'ok': True}])
        self.assertEqual(rest, b'{"partial"')

    def test_request_and_response_rendering(self):
        req = cli.bridge_request([('mc_chat_history', {'limit': 3}), ('mc_snapshot', {})], '/out')
        self.assertEqual(req, {'calls': [{'name': 'mc_chat_history', 'arguments': {'limit': 3}},
                                         {'name': 'mc_snapshot', 'arguments': {}}], 'out_dir': '/out'})
        code, text, tools, error = cli.format_bridge_response(
            {'ok': False, 'error': None, 'results': [
                {'name': 'mc_screenshot', 'ms': 12, 'content': [{'type': 'image', 'file': '/out/a.jpg'}]},
                {'name': 'mc_run_command', 'ms': 30, 'isError': True,
                 'content': [{'type': 'text', 'text': 'nope'}]}]})
        self.assertEqual((code, text, tools), (1, '[image saved /out/a.jpg]\nnope\n', [12, 30]))

    def test_no_implicit_connect_for_the_bridge(self):
        pairs = cli.guard_tools([('mc_snapshot', {})], ToolGuardTest.PORTS, implicit_connect=False)
        self.assertEqual(pairs, [('mc_snapshot', {})])

    def test_exchange_streams_progress_until_result(self):
        with scratch_dir() as d:
            path = Path(d) / 'c.sock'
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(path))
            server.listen(1)

            def handler(req, send):
                send({'event': 'progress', 'message': 'step'})
                send({'event': 'result', 'ok': True, 'echo': req})

            def serve():
                conn, _ = server.accept()
                with conn:
                    uds.serve_lines(conn, handler)
            t = threading.Thread(target=serve)
            t.start()
            got = list(uds.exchange(path, {'op': 'restart'}, timeout=5))
            t.join()
            server.close()
        self.assertEqual(got, [{'event': 'progress', 'message': 'step'},
                               {'event': 'result', 'ok': True, 'echo': {'op': 'restart'}}])


class RestartTest(unittest.TestCase):
    def test_jar_diff(self):
        jars = [{'name': 'A.jar', 'sha256': 'a1', 'source': '/s/A.jar', 'kind': 'module'},
                {'name': 'B.jar', 'sha256': 'b1', 'source': '/s/B.jar', 'kind': 'download'}]
        updated, lines = supervisor.diff_jars(jars, {'/s/A.jar': 'a1', '/s/B.jar': 'b2'})
        self.assertEqual(lines, ['A.jar: unchanged', 'B.jar: sha256 b1 → b2'])
        self.assertEqual([j['sha256'] for j in updated], ['a1', 'b2'])
        self.assertEqual(jars[1]['sha256'], 'b1')

    def test_join_lines(self):
        rx = supervisor.joined_pattern('e2e_tester')
        self.assertTrue(rx.search('[05:45:41 INFO]: e2e_tester joined the game'))
        self.assertTrue(rx.search('[05:45:41 INFO]: e2e_tester[/127.0.0.1:56064] logged in with entity id 11'))
        self.assertFalse(rx.search('[05:45:41 INFO]: e2e_tester joined the server.'))
        self.assertFalse(rx.search('[05:45:41 INFO]: xe2e_tester joined the game'))

    def test_plugin_issue_lines(self):
        self.assertTrue(supervisor.PLUGIN_ISSUE.search('[05:38:40 ERROR]: [ExamplePlugin] The shared feature flag'))
        self.assertTrue(supervisor.PLUGIN_ISSUE.search('[05:38:40 WARN]: [PlayerPoints] x'))
        self.assertFalse(supervisor.PLUGIN_ISSUE.search('[05:38:40 INFO]: [ExamplePlugin] Enabling'))
        self.assertFalse(supervisor.PLUGIN_ISSUE.search('[05:38:40 WARN]: **** SERVER IS RUNNING'))


class IdentityAndCacheTest(unittest.TestCase):
    def test_build_identity(self):
        text = cli.render_build_identity(
            {'commit': 'abc', 'branch': 'b', 'dirty': True},
            {'paper_build': 132, 'manifests': ['/m.toml'],
             'jars': [{'name': 'A.jar', 'sha256': 'f' * 64, 'kind': 'module', 'module': ':plugins:a',
                       'source': '/x/A.jar'}]})
        self.assertIn('git commit: abc\n', text)
        self.assertIn('git dirty: true\n', text)
        self.assertIn(f'jar: A.jar sha256={"f" * 64} module :plugins:a\n', text)
        text = cli.render_build_identity(
            {'commit': 'abc', 'branch': 'b', 'dirty': False},
            {'paper_build': 132, 'jars': [{'name': 'A.jar', 'sha256': 'f' * 64, 'kind': 'module',
                                           'module': ':plugins:a', 'source': '/x/A.jar', 'build_commit': 'fc131c51'}]})
        self.assertIn(f'jar: A.jar sha256={"f" * 64} module :plugins:a build-commit=fc131c51\n', text)

    def test_cached_paper_needs_matching_request_and_jar(self):
        config = base_config()
        with scratch_dir() as d, mock.patch.dict(os.environ, {'MC_AI_E2E_HOME': d}):
            self.assertIsNone(setup.cached_paper(config))
            pdir = setup.paper_dir(config)
            pdir.mkdir(parents=True)
            common.write_json(setup.resolved_path(config), {'requested': 'latest', 'build': 7})
            self.assertIsNone(setup.cached_paper(config))  # jar missing
            (pdir / 'paper-7.jar').write_bytes(b'x')
            self.assertEqual(setup.cached_paper(config)['build'], 7)
            config['paper']['build'] = 8
            self.assertIsNone(setup.cached_paper(config))  # pinned to another build


DIAMOND = {'id': 'minecraft:diamond', 'count': 5, 'name': '§bShiny', 'lore': ['§7one', 'two']}


class RunSummaryTest(unittest.TestCase):
    def test_evidence_dir_is_absolute_and_reason_shown(self):
        state = {'run_id': 'r1', 'args': {'label': 'x'}, 'state': 'degraded', 'evidence_dir': 'build/e2e/runs/r1',
                 'reason': 'plugin errors after restart (see mc-ai-e2e log)', 'timings': {}}
        out = cli.summary(state, '/runs/r1')
        self.assertTrue(Path(out['evidence_dir']).is_absolute())
        self.assertEqual(out['reason'], state['reason'])
        self.assertIn('degraded', supervisor.USABLE)


class ClickMappingTest(unittest.TestCase):
    def test_flags_map_to_click_types(self):
        spec = client.click_spec
        self.assertEqual(spec(3), (3, 0, 'PICKUP'))
        self.assertEqual(spec(3, right=True), (3, 1, 'PICKUP'))
        self.assertEqual(spec(3, shift=True), (3, 0, 'QUICK_MOVE'))
        self.assertEqual(spec(3, middle=True), (3, 2, 'CLONE'))
        self.assertEqual(spec(3, double=True), (3, 0, 'PICKUP_ALL'))
        self.assertEqual(spec(3, drop=True), (3, 0, 'THROW'))
        self.assertEqual(spec(3, drop_stack=True), (3, 1, 'THROW'))
        self.assertEqual(spec(3, hotbar=1), (3, 0, 'SWAP'))
        self.assertEqual(spec(3, hotbar=9), (3, 8, 'SWAP'))
        self.assertEqual(spec(3, offhand=True), (3, 40, 'SWAP'))
        self.assertEqual(spec(None, outside=True), (-999, 0, 'PICKUP'))
        self.assertEqual(spec(None, outside=True, right=True), (-999, 1, 'PICKUP'))

    def test_conflicting_or_missing_arguments(self):
        for kwargs in ({'shift': True, 'double': True}, {'right': True, 'drop': True},
                       {'hotbar': 10}, {'outside': True, 'shift': True}):
            with self.assertRaises(client.ClientError):
                client.click_spec(3, **kwargs)
        with self.assertRaises(client.ClientError):
            client.click_spec(None)

    def test_drag_is_quick_craft_start_add_end(self):
        self.assertEqual(client.drag_clicks([1, 2, 3]), [(-999, 0), (1, 1), (2, 1), (3, 1), (-999, 2)])
        self.assertEqual(client.drag_clicks([4], right=True), [(-999, 4), (4, 5), (-999, 6)])
        with self.assertRaises(client.ClientError):
            client.drag_clicks([])


class ClientFormattingTest(unittest.TestCase):
    def screen(self, slots, cursor=None, title='Chest', cid=1):
        return {'open': True, 'cls': 'ContainerScreen', 'title': title, 'container': True,
                'containerId': cid, 'menuType': 'minecraft:generic_9x3', 'size': 27,
                'slots': [{'idx': i, 'menu': i < 27, 'item': it} for i, it in slots], 'cursor': cursor}

    def test_strip_colour_codes(self):
        self.assertEqual(client.strip('§aGreen §l§cbold§r end§'), 'Green bold end')
        self.assertEqual(client.strip(None), '')

    def test_item_line(self):
        self.assertEqual(client.format_item(DIAMOND), 'minecraft:diamond x5 "Shiny" | one | two')
        self.assertEqual(client.format_item(None), 'empty')
        self.assertEqual(client.format_item({'id': 'minecraft:bow', 'count': 1, 'damage': 3, 'maxDamage': 384}),
                         'minecraft:bow x1 dmg 3/384')

    def test_screen_listing_marks_the_inventory_boundary(self):
        text = client.format_screen(self.screen([(0, DIAMOND), (30, {'id': 'minecraft:stone', 'count': 1})]))
        self.assertEqual(text.splitlines(), [
            'minecraft:generic_9x3 "Chest" size=27 id=1', '0 minecraft:diamond x5 "Shiny" | one | two',
            '-- player inventory (from slot 27: inv:0-26 = 27-53, hotbar:1-9 = 54-62)', '30 (inv:3) minecraft:stone x1', 'cursor: empty'])
        self.assertEqual(client.format_screen({'open': False}), 'no screen open')
        sign = client.format_screen({'open': True, 'cls': 'SignEditScreen', 'title': 'Edit', 'container': False,
                                     'lines': ['a', ''], 'line': 1, 'widgets': [{'type': 'Button', 'text': 'Done'}]})
        self.assertEqual(sign.splitlines(), ['SignEditScreen "Edit"', 'line 0: "a"', 'line 1*: ""', 'Button "Done"'])

    def test_change_summary(self):
        before = self.screen([(0, DIAMOND)])
        after = self.screen([(5, DIAMOND)], cursor={'id': 'minecraft:stone', 'count': 2})
        self.assertEqual(client.format_changes(before, after).splitlines(), [
            '0: minecraft:diamond x5 "Shiny" | one | two -> empty',
            '5: empty -> minecraft:diamond x5 "Shiny" | one | two', 'cursor: minecraft:stone x2'])
        self.assertEqual(client.format_changes(before, before), 'no slot changed\ncursor: empty')
        self.assertEqual(client.format_changes(before, {'open': False}), 'screen closed')
        moved = client.format_changes(before, self.screen([], title='Shop', cid=2))
        self.assertEqual(moved.splitlines()[0], 'screen: "Shop" (minecraft:generic_9x3)')

    def test_tool_list(self):
        self.assertEqual(cli.format_tool_list([{'name': 'mc_x', 'required': ['a'], 'optional': ['b']},
                                               {'name': 'mc_y'}]), 'mc_x a* b\nmc_y')

    def test_inflate_parses_component_strings(self):
        self.assertEqual(client.inflate({'json': '{"text":"a"}', 'loreJson': ['"x"'], 'plain': '{"no"'}),
                         {'json': {'text': 'a'}, 'loreJson': ['x'], 'plain': '{"no"'})


class ChatMarkTest(unittest.TestCase):
    MESSAGES = [{'plain': 'c', 'addedTime': 30}, {'plain': 'b', 'addedTime': 20}, {'plain': 'a', 'addedTime': 10}]

    def test_since_mark(self):
        self.assertEqual(client.messages_since(self.MESSAGES, {'addedTime': 20, 'plain': 'b'}),
                         ([{'plain': 'c', 'addedTime': 30}], True))
        self.assertEqual(client.messages_since(self.MESSAGES, None)[0][0]['plain'], 'a')  # oldest first
        self.assertEqual(client.messages_since(self.MESSAGES, client.chat_mark(self.MESSAGES)), ([], True))

    def test_mark_gone_or_older(self):
        shown, found = client.messages_since(self.MESSAGES, {'addedTime': 5, 'plain': 'z'})
        self.assertEqual((len(shown), found), (3, False))  # older than every kept line: maybe lost some
        shown, found = client.messages_since(self.MESSAGES[:2], {'addedTime': 10, 'plain': 'a'})
        self.assertEqual(len(shown), 2)
        self.assertEqual(client.chat_mark([]), {'addedTime': -1, 'plain': None})

    def test_cmd_flags_at_the_end(self):
        f = cli.split_cmd_flags(['/say', 'hi', '--wait', '3', '--json'])
        self.assertEqual((f['command'], f['wait'], f['json'], f['wait_screen']), ('/say hi', 3.0, True, None))
        f = cli.split_cmd_flags(['give', '@s', 'stone'])
        self.assertEqual((f['command'], f['wait'], f['json'], f['op'], f['as_']), ('give @s stone', 1.5, False, False, None))

    def test_wait_screen_and_leading_flags(self):
        f = cli.split_cmd_flags(['--op', '--as', 'e2e_second', 'sv', '--wait-screen', '6'])
        self.assertEqual((f['command'], f['op'], f['as_'], f['wait_screen']), ('sv', True, 'e2e_second', 6.0))
        f = cli.split_cmd_flags(['trimer', '--wait-screen'])
        self.assertEqual((f['command'], f['wait_screen']), ('trimer', cli.DEFAULT_WAIT_SCREEN))
        f = cli.split_cmd_flags(['tp', '1', '2', '3', '--wait-screen', '2.5', '--json'])
        self.assertEqual((f['command'], f['wait_screen'], f['json']), ('tp 1 2 3', 2.5, True))


class GroovyPlumbingTest(unittest.TestCase):
    def test_literals(self):
        lit = client.groovy_literal
        self.assertEqual(lit({'a': [1, 2.5, True, None], 'b': "it's $x\n"}),
                         "['a': [1, 2.5d, true, null], 'b': 'it\\'s \\$x\\n']")
        self.assertEqual(lit({}), '[:]')
        self.assertEqual(lit(2**40), f'{2**40}L')

    def test_params(self):
        self.assertEqual([client.parse_param(v) for v in ('3', '1.5', 'true', 'null', 'abc')],
                         [3, 1.5, True, None, 'abc'])

    def test_execute_output_parsing(self):
        text = 'printed\n\n{\n  "type": "string",\n  "value": "{\\"a\\":[1]}"\n}\n'
        self.assertEqual(client.parse_execute_text(text), ('printed', {'a': [1]}))
        table = '{"type":"table","value":{"n":{"type":"nil"},"l":{"type":"table","value":[{"type":"number","value":2}]}}}'
        self.assertEqual(client.parse_execute_text(table)[1], {'n': None, 'l': [2]})
        self.assertEqual(client.parse_execute_text('Error: x\n'), ('Error: x', None))

    def test_prelude_is_installed_once(self):
        lean, full = client.build_code('screen', {'all': True}), client.build_code('screen', {}, with_prelude=True)
        _, version, names = client.prelude()
        self.assertIn(f"throw new IllegalStateException('{client.NEED_PRELUDE}')", lean)
        self.assertIn('def J = oge.J', lean)
        self.assertNotIn('def J = oge.J', full)
        self.assertIn(f"oge = [version: '{version}'", full)
        self.assertIn('screenInfo', names)
        self.assertTrue(lean.startswith("def P = ['all': true]\n"))
        with self.assertRaises(client.ClientError):
            client.script_path('no-such-script')

    def test_missing_prelude_resends_the_whole_request_with_it(self):
        sent = []

        def fake_bridge(state, calls):
            sent.append(calls)
            if client.NEED_PRELUDE in calls[0][1]['code'] and len(sent) == 1:
                raise client.ClientError(f'mc_execute: Error: runtime error: {client.NEED_PRELUDE}')
            return [{'content': [{'type': 'text', 'text': '{"type":"string","value":"{\\"ok\\":1}"}'}]}] * len(calls)
        with mock.patch.object(client, 'bridge', fake_bridge):
            _, value = client.run_script({}, 'cmd', {'phase': 'poll'},
                                         before=[client.script('cmd', {'phase': 'base'}), ('mc_run_command', {'command': 'x'})])
        self.assertEqual(value, {'ok': 1})
        self.assertEqual(len(sent), 2)
        self.assertNotIn('def J = oge.J', sent[1][0][1]['code'])  # both scripts carry the prelude
        self.assertNotIn('def J = oge.J', sent[1][2][1]['code'])
        self.assertEqual(sent[1][1], ('mc_run_command', {'command': 'x'}))

    def test_every_script_compiles_against_the_prelude_names(self):
        for path in client.GROOVY_DIR.glob('*.groovy'):
            if not path.name.startswith('_'):
                self.assertTrue(client.build_code(path.stem).endswith(path.read_text()))


class GuideTest(unittest.TestCase):
    def test_sections(self):
        text = '# Guide\nintro\n## Run lifecycle\na\n## Commands & flags\nb\n'
        self.assertEqual([n for n, _ in cli.guide_sections(text)], ['intro', 'run-lifecycle', 'commands-flags'])
        self.assertEqual(dict(cli.guide_sections(text))['run-lifecycle'], '## Run lifecycle\na\n')

    def test_shipped_guide_has_sections_and_version_is_set(self):
        names = [n for n, _ in cli.guide_sections(common.GUIDE.read_text())]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn('rules', names)
        self.assertRegex(common.version(), r'^\d+\.\d+\.\d+$')


if __name__ == '__main__':
    unittest.main()


class ConsoleReplyTest(unittest.TestCase):
    def test_reply_lines_drop_prefixes_rcon_chatter_and_the_command_echo(self):
        lines = ['[06:51:10] [Server thread/INFO]: [ExamplePlugin] CONSOLE sender=CONSOLE cancelled=false command=/list',
                 '[06:51:10] [RCON Listener #1/INFO]: Thread RCON Client /127.0.0.1 started',
                 '[06:51:10] [Server thread/INFO]: SERVER \u00bb There are 1 out of 4 players online.',
                 '[06:51:10] [Server thread/INFO]: Default: \u00a7ae2e_tester']
        self.assertEqual(cli.console_reply(lines, 'list'),
                         'SERVER \u00bb There are 1 out of 4 players online.\nDefault: e2e_tester')
        self.assertEqual(cli.console_reply([], 'list'), '')

    def test_failure_detection(self):
        for text in ("Unknown item 'minecraft:x'\n...tester x<--[HERE]", "Expected ']'",
                     'No player was found', 'SERVER \u00bb bundle[x] is not an item. Use its key, such as y.',
                     'Incorrect argument for command'):
            self.assertTrue(cli.console_failed(text), text)
        for text in ('Gave 1 [Bundle] to e2e_tester', 'There are 1 of a max of 4 players online: a', ''):
            self.assertFalse(cli.console_failed(text), text)


class CmdOpTest(unittest.TestCase):
    def test_leading_op_flag(self):
        f = cli.split_cmd_flags(['--op', 'trimer', '--op'])
        self.assertEqual((f['command'], f['op']), ('trimer --op', True))
        self.assertFalse(cli.split_cmd_flags(['trimer'])['op'])


class ItemTest(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(cli.item_target(['held']), ('held', None))
        self.assertEqual(cli.item_target(['slot', '12']), ('slot', 12))
        with self.assertRaises(SystemExit):
            cli.item_target(['slot'])
        with self.assertRaises(SystemExit):
            cli.item_target(['mainhand'])

    def test_detail(self):
        v = {'where': 'menu slot 0', 'item': {'id': 'minecraft:paper', 'count': 1, 'name': 'Season Access',
                                              'lore': ['a', 'b']},
             'components': {'minecraft:custom_data': {'x': 1}, 'minecraft:bundle_contents': None},
             'removed': ['minecraft:food']}
        self.assertEqual(client.format_item_detail(v).splitlines(), [
            'menu slot 0: minecraft:paper x1', 'name: "Season Access"', 'lore: "a" | "b"',
            'minecraft:bundle_contents = absent', 'minecraft:custom_data = {"x":1}',
            '!minecraft:food (removed from the defaults)',
            "(the item type's default components are not shown; --defaults, with a real client)"])
        self.assertNotIn('default components', client.format_item_detail(v, defaults=True))
        self.assertEqual(client.format_item_detail({'where': 'cursor'}), 'cursor: empty')


class ScreenCollapseTest(unittest.TestCase):
    PANE = {'id': 'minecraft:gray_stained_glass_pane', 'count': 1, 'hidden': True}
    PAPER = {'id': 'minecraft:paper', 'count': 1, 'name': 'Season Access'}

    def test_ranges(self):
        self.assertEqual(client.slot_ranges([20, 0, 1, 2, 9, 10, 11]), '0-2,9-11,20')
        self.assertEqual(client.slot_ranges([5]), '5')
        self.assertEqual(client.slot_ranges([]), '')

    def test_unnamed_items_are_listed(self):
        self.assertEqual(client.format_item(self.PANE), 'minecraft:gray_stained_glass_pane x1 (no name)')
        self.assertEqual(client.format_item({'id': 'minecraft:stone', 'count': 2, 'name': ' '}),
                         'minecraft:stone x2 (no name)')

    def test_collapsed_listing(self):
        slots = [(i, self.PAPER) for i in (0, 1, 2, 9, 10, 11, 18, 19, 20)] + [(4, self.PANE), (30, self.PANE)]
        info = {'open': True, 'cls': 'ContainerScreen', 'title': 'Season', 'container': True, 'containerId': 3,
                'menuType': 'minecraft:generic_9x3', 'size': 27, 'cursor': None,
                'slots': [{'idx': i, 'menu': i < 27, 'item': it} for i, it in sorted(slots)]}
        self.assertEqual(client.format_screen(info, collapse=True).splitlines(), [
            'minecraft:generic_9x3 "Season" size=27 id=3 | Slots used: 10/27',
            '0-2,9-11,18-20 minecraft:paper x1 "Season Access"',
            '4 minecraft:gray_stained_glass_pane x1 (no name)',
            '-- player inventory (from slot 27: inv:0-26 = 27-53, hotbar:1-9 = 54-62)',
            '30 minecraft:gray_stained_glass_pane x1 (no name)',
            'cursor: empty'])
        self.assertEqual(len(client.format_screen(info).splitlines()), 14)  # uncollapsed: one per slot


class ResourceTuningTest(unittest.TestCase):
    def test_jvm_env_and_bridge_fps(self):
        self.assertEqual(supervisor.jvm_env({'env': {'MALLOC_ARENA_MAX': 2}}), {'MALLOC_ARENA_MAX': '2'})
        self.assertEqual(supervisor.jvm_env({}), {})
        config = base_config()
        self.assertEqual(supervisor.bridge_fps_env(config['client']),
                         {'FPS': '10', 'IDLE_FPS': '2', 'IDLE_AFTER_SECONDS': '15'})
        self.assertEqual(supervisor.bridge_fps_env({})['IDLE_FPS'], '0')
        self.assertEqual(config['client']['options']['maxFps'], str(config['client']['fps']))

    def test_cds_args(self):
        self.assertEqual(supervisor.cds_args({}, 'server-1'), [])
        with scratch_dir() as d, mock.patch.dict(os.environ, {'MC_AI_E2E_HOME': d}):
            args = supervisor.cds_args({'cds': True}, 'server-132')
            self.assertEqual(args[0], '-XX:+AutoCreateSharedArchive')
            self.assertTrue(args[1].endswith('/cds/server-132.jsa'))
            self.assertTrue((Path(d) / 'cds').is_dir())


PAPER_GLOBAL = '''# comment: chunk-system is below
chunk-system:
  io-threads: -1
  worker-threads: -1
misc:
  chat-threads:
    chat-executor-core-size: -1
    chat-executor-max-size: -1
  region-file-cache-size: 256
spark:
  enable-immediately: false
  enabled: true
'''


class ServerFilesTest(unittest.TestCase):
    def test_patch_sets_nested_scalars_and_keeps_the_rest(self):
        text, missing = render.patch_yaml(PAPER_GLOBAL, {'chunk-system.io-threads': 1, 'spark.enabled': False,
                                                         'misc.chat-threads.chat-executor-max-size': 1})
        self.assertEqual(missing, [])
        self.assertIn('  io-threads: 1\n  worker-threads: -1\n', text)
        self.assertIn('    chat-executor-core-size: -1\n    chat-executor-max-size: 1\n', text)
        self.assertIn('  enable-immediately: false\n  enabled: false\n', text)
        self.assertTrue(text.startswith('# comment: chunk-system is below\n'))
        self.assertEqual(len(text.splitlines()), len(PAPER_GLOBAL.splitlines()))

    def test_missing_key_and_mapping_are_reported_not_added(self):
        text, missing = render.patch_yaml(PAPER_GLOBAL, {'chunk-system.gone': 1, 'misc.chat-threads': 1,
                                                         'enabled': False})
        self.assertEqual(missing, ['chunk-system.gone', 'enabled', 'misc.chat-threads'])
        self.assertEqual(text, PAPER_GLOBAL)

    def test_base_config_keys_exist_in_a_paper_layout(self):
        values = base_config()['server_files']['config/paper-global.yml']
        _, missing = render.patch_yaml(PAPER_GLOBAL, values)
        self.assertEqual(missing, [])
        self.assertEqual(base_config()['server_files']['spigot.yml'], {'settings.netty-threads': 1})

    def test_supervisor_applies_and_logs_missing(self):
        with scratch_dir() as d:
            server = Path(d)
            (server / 'config').mkdir()
            (server / 'config' / 'paper-global.yml').write_text(PAPER_GLOBAL)
            sup = supervisor.Supervisor.__new__(supervisor.Supervisor)
            sup.config, logged = {'server_files': {'config/paper-global.yml': {'spark.enabled': False, 'x.y': 1},
                                                   'spigot.yml': {'settings.netty-threads': 1}}}, []
            sup.log = logged.append
            sup.patch_server_files(server)
            self.assertIn('  enabled: false\n', (server / 'config' / 'paper-global.yml').read_text())
            self.assertEqual(len(logged), 2)
            self.assertIn('has no x.y', logged[0])
            self.assertIn('spigot.yml does not exist', logged[1])


class MemoryCapTest(unittest.TestCase):
    def test_parse_cap(self):
        self.assertEqual(memcap.parse_cap('400M'), 400)
        self.assertEqual(memcap.parse_cap('1G'), 1024)
        for off in ('', '0', 0, None, ' '):
            self.assertIsNone(memcap.parse_cap(off), off)
        with self.assertRaises(ValueError):
            memcap.parse_cap('lots')

    def test_largest_wins(self):
        self.assertEqual(memcap.largest_heap(['448M', '1G', '512M', None]), '1G')
        self.assertIsNone(memcap.largest_heap([None]))
        self.assertEqual(memcap.largest_cap(['400M', '450M', None]), '450M')
        self.assertEqual(memcap.largest_cap(['400M', '0']), '0')  # off counts as unlimited
        self.assertIsNone(memcap.largest_cap([None]))

    def test_reclaim_plan(self):
        mb = 2**20
        self.assertEqual(memcap.reclaim_plan(500 * mb, 400 * mb, 48 * mb), [48 * mb, 48 * mb, 4 * mb])
        self.assertEqual(memcap.reclaim_plan(400 * mb, 400 * mb, 48 * mb), [])
        self.assertEqual(memcap.reclaim_plan(300 * mb, 400 * mb, 48 * mb), [])
        self.assertEqual(memcap.next_reclaim(430 * mb, 400 * mb, 48 * mb), 30 * mb)

    def test_base_defaults(self):
        paper = base_config()['paper']
        self.assertEqual((paper['heap'], paper['memory_high'], paper['memory_reclaim_step_mb']), ('448M', '400M', 32))
        self.assertIn('-Xmn32m', paper['jvm_args'])
        self.assertIn('-Xms64M', paper['jvm_args'])
        self.assertEqual(base_config()['server_properties']['view-distance'], '3')
        self.assertEqual(base_config()['server_properties']['max-players'], '8')

    def test_manifest_sizes(self):
        m = manifest.parse({'jar': 'A.jar', 'heap': '512M', 'memory_high': '450M'}, ':a')
        self.assertEqual((m['heap'], m['memory_high']), ('512M', '450M'))
        self.assertEqual(manifest.parse({'jar': 'A.jar', 'memory_high': '0'}, ':a')['memory_high'], '0')
        self.assertIsNone(manifest.parse({'jar': 'A.jar'}, ':a')['heap'])
        for data in ({'heap': 'big'}, {'heap': 512}, {'heap': '0'}, {'memory_high': 'x'}, {'memory_high': 450}):
            with self.assertRaises(manifest.ManifestError, msg=data):
                manifest.parse({'jar': 'A.jar', **data}, ':a')

    def test_run_memory_max_wins_over_config_and_manifests(self):
        config = base_config()
        mods = [{'module': ':a', 'heap': '384M', 'memory_high': '450M'},
                {'module': ':b', 'heap': '640M', 'memory_high': None}]
        heap, cap, line = cli.server_memory(config, mods)
        self.assertEqual((heap, cap), ('640M', '450M'))
        self.assertEqual(line, 'server heap 640M, idle memory cap 450M (raised by :a, :b)')
        self.assertEqual(cli.server_memory(config, [])[:2], ('448M', '400M'))
        self.assertEqual(cli.server_memory(config, [{'module': ':c', 'heap': None, 'memory_high': '0'}])[2],
                         'server heap 448M, idle memory cap off (raised by :c)')

    def test_cgroup_stats_and_split(self):
        with scratch_dir() as d:
            unit = Path(d) / 'mc-ai-e2e-x.service'
            unit.mkdir()
            with self.assertRaises(memcap.Unavailable):
                memcap.ServerCgroup.create(unit)  # no cgroup.controllers: not a cgroup
            (unit / 'cgroup.controllers').write_text('cpu pids\n')
            with self.assertRaisesRegex(memcap.Unavailable, 'no memory controller'):
                memcap.ServerCgroup.create(unit)
            server = unit / 'server'
            server.mkdir()
            for name, value in (('memory.current', 300 * 2**20), ('memory.zswap.current', 20 * 2**20),
                                ('memory.peak', 900 * 2**20), ('memory.high', 'max')):
                (server / name).write_text(f'{value}\n')
            (server / 'memory.stat').write_text('anon 1\nzswapped 104857600\nfile 2\n')
            self.assertEqual(memcap.stats(server), {'current_mb': 300, 'zswap_mb': 20, 'peak_mb': 900,
                                                    'high_mb': None, 'zswapped_mb': 100})
            (server / 'memory.high').write_text('419430400\n')
            self.assertEqual(memcap.stats(server)['high_mb'], 400)
            self.assertEqual(memcap.stats(unit / 'gone'), {})
            self.assertEqual(memcap.stats(None), {})
            launcher = memcap.ServerCgroup(server).launcher()
            self.assertEqual(launcher[-1], str(server / 'cgroup.procs'))

    def test_status_line(self):
        row = {'server_rss_mb': 350, 'server_cgroup_mb': 380, 'server_zswap_mb': 40, 'server_zswapped_mb': 180,
               'server_memory_high_mb': 400, 'memory_cap': 'capped'}
        self.assertEqual(cli.format_server_memory(row), ' server=350MB zswap=40MB(180MB raw) cap=400MB [capped]')
        self.assertEqual(cli.format_server_memory({**row, 'server_rss_mb': None}), '')
        self.assertEqual(cli.format_server_memory({**row, 'server_cgroup_mb': None, 'memory_cap': 'unavailable'}),
                         ' server=350MB [unavailable]')

    def test_two_probe_timeouts_lift_the_cap(self):
        sup = supervisor.Supervisor.__new__(supervisor.Supervisor)
        sup.state, logged, saved = {'memory_cap': 'capped', 'ports': {'rcon': 1}, 'rcon_password': 'p'}, [], []
        sup.log, sup.save = logged.append, lambda **kw: (saved.append(kw), sup.state.update(kw))
        sup.server_cg, sup.cap_generation, sup.probe_failures, sup.next_probe = mock.Mock(), 0, 0, 0
        sup.cap_lock = threading.Lock()
        sup.probe_rcon = mock.Mock()
        sup.probe_rcon.command.side_effect = TimeoutError
        sup.probe_capped_server()
        self.assertEqual(sup.state['memory_cap'], 'capped')
        sup.next_probe = 0
        sup.probe_capped_server()
        sup.server_cg.set_high.assert_called_once_with('max')
        self.assertEqual(sup.state['memory_cap'], 'lifted')
        sup.next_probe, sup.state['memory_cap'] = 0, 'capped'
        sup.probe_failures = 1
        sup.probe_rcon.command.side_effect, sup.probe_rcon.command.return_value = None, 'There are 1 of a max'
        sup.probe_capped_server()  # an answer resets the count
        self.assertEqual(sup.probe_failures, 0)


from mc_ai_e2e import drivers, normalize, players, recipes  # noqa: E402


class PlayerNameTest(unittest.TestCase):
    def test_valid_and_invalid_names(self):
        for name in ('e2e_tester', 'Abc', 'a' * 16, 'x_1'):
            self.assertEqual(players.check_name(name), name)
        for name in ('ab', 'a' * 17, 'bad-name', 'with space', 'ümlaut', '', None):
            with self.assertRaises(players.PlayerError):
                players.check_name(name)

    def test_plan(self):
        self.assertEqual(players.plan(None), [{'name': 'e2e_tester', 'driver': 'bot', 'op': False}])
        plan = players.plan(['one', 'two'], client=True, op=True)  # the camera takes `one` once it joined
        self.assertEqual([(p['name'], p['driver'], p['op']) for p in plan],
                         [('one', 'bot', True), ('two', 'bot', False)])
        with self.assertRaises(players.PlayerError):
            players.plan(['dup', 'DUP'])

    def test_find_and_legacy_runs(self):
        state = {'run_id': 'r', 'players': players.plan(['one', 'two'])}
        self.assertEqual(players.find(state)['name'], 'one')
        self.assertEqual(players.find(state, 'TWO')['name'], 'two')
        with self.assertRaisesRegex(players.PlayerError, 'no player three'):
            players.find(state, 'three')
        legacy = {'run_id': 'r', 'player': 'old', 'args': {'op': True}}
        self.assertEqual(players.of(legacy), [{'name': 'old', 'driver': 'client', 'op': True}])
        with self.assertRaisesRegex(players.PlayerError, 'no players'):
            players.find({'run_id': 'r', 'args': {'no_client': True}})

    def test_client_only_commands_name_the_way_out(self):
        state = {'run_id': 'r', 'players': players.plan(['one', 'two'])}
        with self.assertRaisesRegex(drivers.ClientError, r'shot needs the camera.*does not have the camera.*'
                                                         r'mc-ai-e2e camera r on.*shot <run> <name> --do'):
            drivers.needs_client(state, players.find(state), 'shot')
        state['players'][0]['driver'] = 'client'  # camera on for `one`
        drivers.needs_client(state, players.find(state), 'shot')
        with self.assertRaisesRegex(drivers.ClientError, 'two is a bot.*--as one'):
            drivers.needs_client(state, players.find(state, 'two'), 'record')


class NormaliseTest(unittest.TestCase):
    def test_text_components(self):
        t = normalize.text
        self.assertEqual(t({'text': 'x'}), 'x')
        self.assertEqual(t({'': 'x'}), 'x')
        self.assertEqual(t({'text': 'Blade', 'italic': 0, 'color': 'gold'}),
                         {'color': 'gold', 'italic': False, 'text': 'Blade'})
        self.assertEqual(t({'type': 'text', 'text': '', 'extra': [{'': 'a'}, {'text': 'b', 'bold': 1}]}),
                         {'extra': ['a', {'bold': True, 'text': 'b'}], 'text': ''})
        self.assertEqual(t({'translate': 'chat.type.text', 'with': [{'text': 'p'}, 3]}),
                         {'translate': 'chat.type.text', 'with': ['p', 3]})
        self.assertEqual(t('plain'), 'plain')
        self.assertEqual(t({'text': 'a', 'bold': True}), {'bold': True, 'text': 'a'})  # idempotent

    def test_angles(self):
        import math
        yaw, pitch = normalize.bot_angles(math.pi, 0)
        self.assertEqual((round(yaw, 6), pitch), (0.0, 0.0))
        self.assertFalse(math.copysign(1, pitch) < 0)  # never prints as -0
        yaw, pitch = normalize.bot_angles(-math.pi / 2, -math.radians(30))
        self.assertAlmostEqual(yaw, -90.0)
        self.assertAlmostEqual(pitch, 30.0)
        self.assertEqual(normalize.wrap_yaw(270.0), -90.0)
        self.assertEqual(normalize.wrap_yaw(-540.0), -180.0)
        h = normalize.hud({'player': {'yawRad': math.pi / 2, 'pitchRad': 0, 'health': 20}})
        self.assertAlmostEqual(h['player']['yaw'], 90.0)
        self.assertEqual(h['player']['health'], 20.0)

    def test_items_and_components_match_across_drivers(self):
        bot = {'id': 'minecraft:diamond_sword', 'count': 1, 'name': 'Blade',
               'nameJson': {'text': 'Blade', 'italic': 0}, 'loreJson': [{'': 'one'}],
               'components': {'minecraft:custom_name': {'text': 'Blade', 'italic': 0},
                              'minecraft:lore': [{'text': 'one'}], 'minecraft:custom_data': {'foo': 1}}}
        client_side = {'id': 'minecraft:diamond_sword', 'count': 1, 'name': 'Blade',
                       'nameJson': {'italic': False, 'text': 'Blade'}, 'loreJson': ['one'],
                       'components': {'minecraft:custom_data': {'foo': 1}, 'minecraft:lore': ['one'],
                                      'minecraft:custom_name': {'italic': False, 'text': 'Blade'}}}
        self.assertEqual(normalize.item(bot), normalize.item(client_side))
        nested = normalize.item({'id': 'minecraft:bundle', 'count': 1, 'components': {
            'minecraft:bundle_contents': [{'id': 'minecraft:paper', 'count': 1,
                                           'components': {'minecraft:item_name': {'text': 'N'}}}]}})
        self.assertEqual(nested['components']['minecraft:bundle_contents'][0]['components'],
                         {'minecraft:item_name': 'N'})

    def test_screens_drop_client_only_fields(self):
        client_side = {'open': True, 'container': True, 'cls': 'ContainerScreen', 'stateId': 4,
                       'menuType': 'minecraft:generic_9x3', 'title': 'Chest', 'containerId': 1, 'size': 27,
                       'slots': [], 'cursor': None}
        bot = {'open': True, 'container': True, 'menuType': 'minecraft:generic_9x3', 'title': 'Chest',
               'containerId': 1, 'size': 27, 'slots': [], 'cursor': None}
        self.assertEqual(normalize.screen(client_side), normalize.screen(bot))
        self.assertEqual(normalize.screen({'open': False, 'lastClose': 3}), {'open': False})
        self.assertEqual(normalize.screen_key({'cls': 'ContainerScreen', 'title': 'Chest', 'menuType': 'm',
                                               'containerId': 2}),
                         {'menuType': 'm', 'title': 'Chest', 'containerId': 2})
        self.assertEqual(normalize.screen_key({'cls': 'TitleScreen', 'title': ''}), {'cls': 'TitleScreen', 'title': ''})
        self.assertNotIn('defaultsHidden', normalize.item_detail({'where': 'held', 'defaultsHidden': 3}))


class PortModeTest(unittest.TestCase):
    def test_slots_have_distinct_ports_and_no_bridge(self):
        config = base_config()
        runs = [slots.ports(config, i) for i in range(config['limits']['slots'])]
        self.assertTrue(all('bridge' not in p for p in runs))
        flat = [v for p in runs for v in p.values()]
        self.assertEqual(len(flat), len(set(flat)))
        self.assertEqual(slots.ports(config, 11)['server'], 25611)

    def test_admission_uses_the_mode_reserve(self):
        config = base_config()
        stat = 'active_file 0\ninactive_file 0\n'
        cg_current, high = 7000 * 2**20, str(10000 * 2**20)
        with mock.patch.object(slots, 'agents_cgroup', return_value=Path('/x')), \
                mock.patch.object(Path, 'read_text', side_effect=[str(cg_current), high, stat] * 2):
            bots_ok, _ = slots.admission(config)
            client_ok, why = slots.admission(config, 2300)
        # 7000 + 1000 <= 10000 - 768, but 7000 + 2300 > 9232
        self.assertTrue(bots_ok)
        self.assertFalse(client_ok, why)


class StartLockTest(unittest.TestCase):
    def test_at_most_n_starts_and_release(self):
        with scratch_dir() as d, mock.patch.object(common, 'runtime_dir', return_value=Path(d)):
            first = slots.try_start(1, 'run-a', 'a')
            self.assertEqual(first[0], 0)
            self.assertIsNone(slots.try_start(1, 'run-b', 'b'))
            self.assertIn('run-a/a', slots.describe_starts(1))
            second = slots.try_start(2, 'run-b', 'b')  # concurrent_starts = 2 admits one more
            self.assertEqual(second[0], 1)
            slots.release(first[1])
            slots.release(second[1])
            self.assertEqual(slots.describe_starts(2), '')

    def test_acquire_waits_and_reports_once(self):
        config = {'limits': {'concurrent_starts': 1}}
        with scratch_dir() as d, mock.patch.object(common, 'runtime_dir', return_value=Path(d)):
            held = slots.try_start(1, 'run-a', 'a')
            messages, calls = [], []

            def cancelled():
                calls.append(1)
                if len(calls) == 3:
                    slots.release(held[1])
                return False
            with mock.patch.object(slots.time, 'sleep'):
                fd = slots.acquire_start(config, 'run-b', 'b', messages.append, cancelled)
            self.assertIsNotNone(fd)
            self.assertEqual(len(messages), 1)
            self.assertIn("waiting for another run's start-up (run-a/a", messages[0])
            slots.release(fd)
            self.assertIsNone(slots.acquire_start(config, 'run-c', 'c', messages.append, lambda: True))


class BotHostFramingTest(unittest.TestCase):
    def test_call_sends_one_request_and_returns_values(self):
        with scratch_dir() as d:
            path = Path(d) / 'players.sock'
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(path))
            srv.listen(1)
            seen = []

            def serve():
                conn, _ = srv.accept()
                with conn:
                    def handler(req, send):
                        seen.append(req)
                        ok = [{'op': c['op'], 'ok': True, 'value': {'n': i}} for i, c in enumerate(req['calls'])]
                        if req['calls'][-1]['op'] == 'boom':
                            ok[-1] = {'op': 'boom', 'ok': False, 'error': 'no player x in this run'}
                        send({'ok': all(r['ok'] for r in ok), 'results': ok})
                    uds.serve_lines(conn, handler)
            for calls, expect in (([{'op': 'ping'}, {'op': 'list'}], [{'n': 0}, {'n': 1}]),
                                  ([{'op': 'ping'}, {'op': 'boom'}], None)):
                t = threading.Thread(target=serve)
                t.start()
                state = {'run_id': 'r', 'run_dir': d, 'state': 'ready'}
                if expect is None:
                    with self.assertRaisesRegex(players.PlayerError, 'no player x'):
                        players.call(state, calls, timeout=5)
                else:
                    self.assertEqual(players.call(state, calls, timeout=5), expect)
                t.join(5)
            srv.close()
            self.assertEqual(seen[0], {'calls': [{'op': 'ping'}, {'op': 'list'}]})
            with self.assertRaisesRegex(players.PlayerError, 'has no bot host'):
                players.call({'run_id': 'r', 'run_dir': str(Path(d) / 'nope'), 'state': 'ready'}, [{'op': 'ping'}])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class BotHostUnitTest(unittest.TestCase):
    def test_node_tests_pass(self):
        tests = [str(common.LIB_DIR / 'players' / 'test' / f) for f in ('convert.test.mjs', 'world.test.mjs')]
        out = subprocess.run(['node', '--test', *tests], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout[-3000:] + out.stderr[-2000:])


class RecipeArgumentsTest(unittest.TestCase):
    def test_validate_checks_types_and_required_groups(self):
        self.assertEqual(recipes.validate('look', {'x': 1, 'y': -60, 'z': 2, 'use': True}),
                         {'x': 1, 'y': -60, 'z': 2, 'use': True})
        self.assertEqual(recipes.validate('look', {'entity': 12, 'attack': True}), {'entity': 12, 'attack': True})
        for params, msg in (({'x': 1, 'y': 2}, 'needs x= y= z= or entity='),
                            ({'x': 1, 'y': 2, 'z': 3, 'entity': 4}, 'not both'),
                            ({'entity': 4, 'use': True, 'attack': True}, 'use=true or attack=true'),
                            ({'x': 1.5, 'y': 2, 'z': 3}, 'whole number'),
                            ({'entity': 4, 'bogus': 1}, "unknown argument 'bogus'")):
            with self.assertRaisesRegex(recipes.RecipeError, msg):
                recipes.validate('look', params)
        with self.assertRaisesRegex(recipes.RecipeError, 'face must be one of'):
            recipes.validate('place', {'x': 1, 'y': 2, 'z': 3, 'face': 'top'})
        with self.assertRaisesRegex(recipes.RecipeError, 'blocks= or x= z='):
            recipes.validate('walk', {'key': 'up'})
        self.assertEqual(recipes.validate('sign', {'line1': 42}), {'line1': '42'})
        with self.assertRaisesRegex(recipes.RecipeError, 'all of x= y= z= or none'):
            recipes.validate('sign', {'x': 1, 'line1': 'a'})
        self.assertEqual(recipes.validate('button', {'label': 'Greet', 'in_who': 'Zed'}),
                         {'label': 'Greet', 'inputs': {'who': 'Zed'}})

    def test_client_only_recipes_say_so_in_one_line(self):
        self.assertIn('needs the real client', recipes.client_only('hover'))
        self.assertIn('needs the real client', recipes.client_only('my/own.groovy'))
        self.assertIsNone(recipes.client_only('break'))
        with self.assertRaisesRegex(recipes.RecipeError, 'no recipe'):
            recipes.client_only('teleport')
        self.assertEqual(recipes.translate('key', {'name': 'swapOffhand'}), ('offhand', {}))
        self.assertEqual(recipes.translate('key', {'name': 'shift', 'hold': 500}), ('hold', {'control': 'sneak', 'ms': 500}))
        self.assertEqual(recipes.translate('key', {'name': 'up', 'hold': 300}), ('hold', {'control': 'forward', 'ms': 300}))
        with self.assertRaisesRegex(recipes.RecipeError, 'needs the real client'):
            recipes.translate('key', {'name': 'inventory'})
        with self.assertRaisesRegex(recipes.RecipeError, 'hold=<ms>'):
            recipes.translate('key', {'name': 'left'})

    def test_wait_conditions_parse(self):
        self.assertEqual(recipes.validate('wait', {'chat': 'hi', 'timeoutMs': 3000}),
                         {'conditions': {'chat': 'hi'}, 'timeoutMs': 3000})
        self.assertEqual(recipes.parse_wait({'entity': 'pig', 'range': 8, 'absent': True}),
                         {'entity': {'type': 'minecraft:pig', 'range': 8, 'absent': True}})
        self.assertEqual(recipes.parse_wait({'block': '8,-60,12', 'is': 'redstone_lamp[lit=true]'}),
                         {'block': {'x': 8, 'y': -60, 'z': 12, 'is': 'redstone_lamp[lit=true]'}})
        self.assertEqual(recipes.parse_wait({'slot': '3', 'item': 'diamond', 'count': 2}),
                         {'slot': {'where': 3, 'item': 'minecraft:diamond', 'count': 2}})
        self.assertEqual(recipes.parse_wait({'slot': 'held', 'item': 'empty', 'hudtitle': 'Go'}),
                         {'slot': {'where': 'held', 'item': 'empty'}, 'hudTitle': 'Go'})
        for params, msg in (({}, 'at least one condition'), ({'block': '1,2'}, 'go together'),
                            ({'block': '1,2', 'is': 'stone'}, "must be 'x,y,z'"), ({'slot': 'head', 'item': 'x'}, 'slot must be'),
                            ({'range': 3}, 'range= goes with entity='), ({'item': 'stone'}, 'go together')):
            with self.assertRaisesRegex(recipes.RecipeError, msg):
                recipes.parse_wait(params)

    def test_results_print_on_one_line(self):
        hit = {'type': 'BLOCK', 'block': 'minecraft:chest', 'pos': [6, -60, 12], 'face': 'north', 'distance': 3.2,
               'yaw': 0, 'pitch': 20.4, 'used': True, 'screen': {'title': 'Chest', 'menuType': 'minecraft:generic_9x3'}}
        self.assertEqual(recipes.format_result('look', hit), 'block minecraft:chest at 6 -60 12 face north (3.2 m), '
                         'yaw 0 pitch 20.4; used -> screen "Chest" (minecraft:generic_9x3)')
        self.assertEqual(recipes.format_result('break', {'block': 'minecraft:oak_planks', 'ms': 3005, 'expectedMs': 3000,
                                                         'now': 'minecraft:air'}),
                         'broke minecraft:oak_planks in 3005 ms (expected 3000 ms); now minecraft:air')
        self.assertEqual(recipes.format_result('pack', {'url': None, 'auto': 'ask'}),
                         'no resource pack request yet; future requests: ask')
        for name, v in (('walk', {'moved': 2.5, 'ms': 600, 'pos': [1, 2, 3]}), ('wait', {'ms': 3, 'screen': None})):
            self.assertNotIn('\n', recipes.format_result(name, v))


class CapPlanTest(unittest.TestCase):
    def test_plan_leaves_headroom_and_stops_without_progress(self):
        plan = memcap.CapPlan.from_config({}, 400)
        self.assertEqual((plan.target, plan.step, plan.settle_s, plan.pause_s), (336 << 20, 32 << 20, 8.0, 0.5))
        self.assertEqual(memcap.CapPlan(100, headroom_mb=80).target, 50 << 20)  # never below half the cap
        self.assertTrue(memcap.CapPlan.progressed(500 << 20, 470 << 20, 32 << 20))
        self.assertFalse(memcap.CapPlan.progressed(500 << 20, 495 << 20, 32 << 20))
        self.assertEqual(len(memcap.reclaim_plan(580 << 20, plan.target, plan.step)), 8)
