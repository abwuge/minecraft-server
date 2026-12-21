import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
import unittest
import urllib.error
from unittest.mock import patch
import uuid
import zipfile

spec = importlib.util.spec_from_file_location('runtime', Path(__file__).parents[1] / 'scripts/mcnet-runtime.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, ONLINE_MODE='true', WHITE_LIST='true', RCON_PASSWORD='test-rcon', VELOCITY_FORWARDING_SECRET='test-forward')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.paths = patch.multiple(r, DATA=self.root/'data', SHARED=self.root/'whitelist', HOST=self.root/'host')
        self.paths.start()
        self.addCleanup(self.paths.stop)
        r.DATA.mkdir()
        r.HOST.mkdir()
        (r.HOST/'.env').write_text('UNRELATED=value\n')

    def test_existing_config_preserved_and_mode_applied(self):
        props = r.DATA/'server/server.properties'
        props.parent.mkdir()
        props.write_text('motd=custom\nwhite-list=false\n')
        toml = props.parent/'config/FabricProxy-Lite.toml'
        toml.parent.mkdir()
        toml.write_text('hackOnlineMode = false\nsecret = "old"\ncustom = 1\n')
        r.prepare_server()
        self.assertIn('motd=custom', props.read_text())
        self.assertIn('white-list=true', props.read_text())
        self.assertIn('hackOnlineMode = true', toml.read_text())
        self.assertIn('custom = 1', toml.read_text())
        self.assertEqual((props.parent/'whitelist.json').resolve(), (r.SHARED/'whitelist.json').resolve())
        os.environ.update(ONLINE_MODE='false', WHITE_LIST='false')
        r.prepare_server()
        self.assertIn('hackOnlineMode = false', toml.read_text())
        self.assertIn('enforce-whitelist=false', props.read_text())

    def test_legacy_backup_detects_saved_world_and_preserves_settings(self):
        path = r.DATA / 'config/prime_backup/config.json'
        path.parent.mkdir(parents=True)
        config = {
            'enabled': True, 'storage_root': './pb_files',
            'server': {'saved_world_regex': ['Saved the game', 'Saved the world'],
                       'save_world_max_wait': '10m'},
            'backup': {'targets': ['SurvivalForever']},
            'scheduled_backup': {'crontab': '*/10 * * * *'},
        }
        path.write_text(json.dumps(config))
        r.prepare_server()
        result = json.loads(path.read_text())
        self.assertTrue(any(re.fullmatch(p, 'System chat: Saved the game')
                            for p in result['server']['saved_world_regex']))
        config['server']['saved_world_regex'].append('System chat: Saved the game')
        self.assertEqual(result, config)
        text = path.read_text()
        r.prepare_server()
        self.assertEqual(path.read_text(), text)

    def test_custom_backup_save_detection_preserved(self):
        path = r.DATA / 'config/prime_backup/config.json'
        path.parent.mkdir(parents=True)
        for patterns in ([], ['custom save complete'], ['(?:System chat: )?Saved the game']):
            text = json.dumps({'enabled': False, 'server': {'saved_world_regex': patterns}})
            path.write_text(text)
            r.prepare_prime_backup()
            self.assertEqual(path.read_text(), text)
        path.unlink()
        r.prepare_prime_backup()
        self.assertFalse(path.exists())

    def test_mirror_save_detection_for_fresh_and_existing_config(self):
        path = r.DATA / 'config/mirror_mcsmcdr/config.json'
        r.prepare_mirror()
        config = json.loads(path.read_text())
        save = config['!!mirror']['command']['action']['sync']['save_world']
        for text in ('Saved the game', 'System chat: Saved the game'):
            self.assertIsNotNone(re.match(save['saved_world_regex'], text))
        config['!!mirror'].update({'mcsm': {'uuid': 'existing'},
                                 'sync': {'world': ['SurvivalForever'], 'target': ['../mirror/server']}})
        save['saved_world_regex'] = '^Saved the game$'
        config['!!custom'] = {'command': {'action': {'sync': {'save_world': {
            'saved_world_regex': '^custom save$'
        }}}}}
        path.write_text(json.dumps(config))
        r.prepare_mirror()
        save['saved_world_regex'] = '^(?:System chat: )?Saved the game$'
        self.assertEqual(json.loads(path.read_text()), config)
        text = path.read_text()
        r.prepare_mirror()
        self.assertEqual(path.read_text(), text)

    def test_main_mirror_connection_and_paths_migrate_without_changing_other_tasks(self):
        connection = self.root / 'connection.json'
        control = {'enable': True, 'url': 'http://mcnet-mcsm-web:23333',
                   'uuid': 'actual-mirror', 'remote_uuid': 'actual-node', 'apikey': 'scoped'}
        connection.write_text(json.dumps(control))
        props = r.DATA / 'server/server.properties'
        props.parent.mkdir()
        props.write_text('level-name=SurvivalForever\n')
        config_path = r.DATA / 'config/mirror_mcsmcdr/config.json'
        with patch.dict(os.environ, SERVER_NAME='main'):
            r.prepare_mirror(connection)
            config = json.loads(config_path.read_text())
            self.assertEqual(config['!!mirror']['mcsm'], control)
            self.assertEqual(config['!!mirror']['sync'], {'world': ['SurvivalForever'],
                             'source': './server', 'target': ['/mirror/server']})
            config['!!mirror']['command']['action']['sync']['require_confirm'] = True
            config['!!mirror']['sync']['world'] = ['custom']
            config['!!extra'] = {'mcsm': {'enable': False}, 'sync': {'target': ['elsewhere']}}
            config_path.write_text(json.dumps(config))
            r.prepare_mirror(connection)
            self.assertEqual(json.loads(config_path.read_text()), config)
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        original = config_path.read_text()
        with patch.dict(os.environ, SERVER_NAME='mirror'):
            r.prepare_mirror(connection)
        self.assertEqual(config_path.read_text(), original)

    def test_union_existing_lists_and_mode_uuid_round_trip(self):
        for name in ('Alice', 'Bob'):
            d = self.root/name/'server'
            d.mkdir(parents=True)
            p = d/'whitelist.json'
            p.write_text(json.dumps([{'uuid':str(uuid.uuid5(uuid.NAMESPACE_DNS,name)), 'name':name}]))
            with r.whitelist_lock(): r.import_server_whitelist(p)
        online = json.loads((r.SHARED/'whitelist.json').read_text())
        self.assertEqual(len(online), 2)
        r.mode('offline')
        self.assertEqual({p['uuid'] for p in json.loads((r.SHARED/'whitelist.json').read_text())}, {r.offline_uuid('Alice'),r.offline_uuid('Bob')} | {p['uuid'] for p in online})
        os.environ['ONLINE_MODE'] = 'false'
        with patch.object(r,'reload_servers'): r.whitelist('sync')
        r.mode('online')
        self.assertEqual(json.loads((r.SHARED/'whitelist.json').read_text()), online)
        self.assertIn('WHITE_LIST=true', (r.HOST/'.env').read_text())

    def test_console_removal_stays_removed_after_sync(self):
        with r.whitelist_lock():
            r.save_players([{'platform':'java','name':'Alice','online_uuid':str(uuid.uuid4())}],True)
        (r.SHARED/'whitelist.json').write_text('[]')
        with patch.object(r,'reload_servers'): r.whitelist('sync')
        self.assertEqual(r.load_players(),[])
        self.assertEqual(json.loads((r.SHARED/'whitelist.json').read_text()),[])

    def test_fresh_and_existing_geyser_floodgate(self):
        plugins = r.DATA/'plugins'
        plugins.mkdir()
        with zipfile.ZipFile(plugins/'floodgate.jar','w') as z:
            z.writestr('config.yml','username-prefix: "old"\nplayer-link:\n  require-link: true\n  enable-global-linking: true\n')
        r.prepare_proxy()
        p = plugins/'Geyser-Velocity/config.yml'
        self.assertIn('auth-type: floodgate', p.read_text())
        self.assertIn('/data/plugins/floodgate/key.pem', p.read_text())
        f = plugins/'floodgate/config.yml'
        self.assertIn('require-link: false', f.read_text())
        self.assertIn('enable-global-linking: true', f.read_text())
        p.write_text(p.read_text()+'custom: keep\n')
        r.prepare_proxy()
        self.assertEqual(p.read_text().count('auth-type:'),1)
        self.assertIn('custom: keep',p.read_text())

    def test_bedrock_linked_and_unlinked(self):
        with patch.object(r,'get_json',side_effect=[{'xuid':'2533274790000000'},None]):
            p = r.lookup_player('bedrock','Test Player')
        self.assertEqual(p['name'],'.Test_Player')
        self.assertEqual(uuid.UUID(p['uuid']).int,2533274790000000)
        identity = str(uuid.uuid4())
        with patch.object(r,'get_json',return_value={'java_id':identity,'java_name':'Linked'}):
            p = r.lookup_player('bedrock','Test Player','2533274790000000')
        self.assertEqual(p['uuid'],identity)
        self.assertEqual(p['name'],'Linked')

    def test_whitelist_on_off_updates_all_and_reloads(self):
        for s in r.SERVICES:
            p = r.HOST/'data'/s/'server/server.properties'
            p.parent.mkdir(parents=True)
            p.write_text('white-list=true\n')
        with patch.object(r,'reload_servers') as reload:
            r.whitelist('off')
            reload.assert_called_once_with(False)
        for s in r.SERVICES:
            self.assertIn('white-list=false',(r.HOST/'data'/s/'server/server.properties').read_text())
        self.assertIn('WHITE_LIST=false',(r.HOST/'.env').read_text())

    def test_offline_console_whitelist_add_resolves_online_uuid_on_mode_online(self):
        os.environ['ONLINE_MODE'] = 'false'
        off_id = r.offline_uuid('Steve')
        mojang_id = uuid.uuid4()
        r.SHARED.mkdir(parents=True, exist_ok=True)
        (r.SHARED / 'whitelist.json').write_text(json.dumps([{'uuid': off_id, 'name': 'Steve'}]))
        with patch.object(r, 'reload_servers'):
            r.whitelist('sync')
        players = json.loads((r.SHARED / 'players.json').read_text())
        self.assertEqual(len(players), 1)
        self.assertEqual(players[0]['platform'], 'java')
        self.assertNotIn('online_uuid', players[0])

        with patch.object(r, 'get_json', return_value={'id': mojang_id.hex, 'name': 'Steve'}) as fetch:
            r.mode('online')
        fetch.assert_called_once_with('https://api.mojang.com/users/profiles/minecraft/Steve', missing=True)
        rendered = json.loads((r.SHARED / 'whitelist.json').read_text())
        self.assertEqual(rendered, [{'uuid': str(mojang_id), 'name': 'Steve'}])
        players = json.loads((r.SHARED / 'players.json').read_text())
        self.assertEqual(players[0]['online_uuid'], str(mojang_id))

    def test_direct_mode_online_imports_offline_whitelist_and_heals_legacy_online_uuid(self):
        os.environ['ONLINE_MODE'] = 'false'
        r.SHARED.mkdir(parents=True, exist_ok=True)
        alex_off = r.offline_uuid('Alex')
        legacy_off = r.offline_uuid('LegacyUser')
        alex_online = uuid.uuid4()
        legacy_online = uuid.uuid4()
        # LegacyUser has corrupted online_uuid == offline_uuid; Alex only exists in whitelist.json
        (r.SHARED / 'players.json').write_text(json.dumps([
            {'platform': 'java', 'name': 'LegacyUser', 'uuid': legacy_off, 'online_uuid': legacy_off}
        ]))
        (r.SHARED / 'whitelist.json').write_text(json.dumps([
            {'uuid': legacy_off, 'name': 'LegacyUser'},
            {'uuid': alex_off, 'name': 'Alex'},
        ]))

        def fake_get_json(url, missing=False):
            if url.endswith('/LegacyUser'):
                return {'id': legacy_online.hex, 'name': 'LegacyUser'}
            if url.endswith('/Alex'):
                return {'id': alex_online.hex, 'name': 'Alex'}
            raise AssertionError(f'unexpected url: {url}')

        with patch.object(r, 'get_json', side_effect=fake_get_json):
            r.mode('online')
        rendered = {e['name']: e['uuid'] for e in json.loads((r.SHARED / 'whitelist.json').read_text())}
        self.assertEqual(rendered, {'LegacyUser': str(legacy_online), 'Alex': str(alex_online)})

    def test_import_entries_deduplicates_offline_and_online_uuids_for_same_player(self):
        off_id = r.offline_uuid('Alice')
        online_id = str(uuid.uuid4())
        for order in (
            [{'uuid': off_id, 'name': 'Alice'}, {'uuid': online_id, 'name': 'Alice'}],
            [{'uuid': online_id, 'name': 'Alice'}, {'uuid': off_id, 'name': 'Alice'}],
        ):
            players = []
            r.import_entries(players, order)
            self.assertEqual(len(players), 1)
            self.assertEqual(players[0]['online_uuid'], online_id)

    def test_get_json_retries_transient_errors_and_skips_client_4xx(self):
        class FakeResponse(io.BytesIO):
            def __init__(self, body, status=200):
                super().__init__(body)
                self.status = status
            def __enter__(self): return self
            def __exit__(self, *args): self.close(); return False

        url = 'https://api.geysermc.org/v2/link/bedrock/12345'
        responses = [
            urllib.error.HTTPError(url, 503, 'Service Unavailable', {}, None),
            urllib.error.HTTPError(url, 429, 'Too Many Requests', {}, None),
            TimeoutError('timed out'),
            FakeResponse(b'{"java_id":"00000000-0000-0000-0000-000000000001","java_name":"Demo"}'),
        ]
        sleeps = []

        def fake_urlopen(req, timeout=20):
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        with patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                patch.object(r.time, 'sleep', side_effect=sleeps.append):
            data = r.get_json(url)
        self.assertEqual(data['java_name'], 'Demo')
        self.assertEqual(sleeps, [1, 2, 4])

        # Non-transient 404 fails immediately without retry
        calls = 0
        def always_404(req, timeout=20):
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)

        with patch.object(r.urllib.request, 'urlopen', side_effect=always_404), \
                patch.object(r.time, 'sleep') as sleep_mock:
            with self.assertRaises(RuntimeError):
                r.get_json(url, missing=False)
            self.assertEqual(calls, 1)
            self.assertIsNone(r.get_json(url, missing=True))
            self.assertEqual(calls, 2)
            sleep_mock.assert_not_called()

        # Exhausted transient errors raise RuntimeError
        sleeps.clear()
        with patch.object(r.urllib.request, 'urlopen', side_effect=TimeoutError('down')), \
                patch.object(r.time, 'sleep', side_effect=sleeps.append):
            with self.assertRaises(RuntimeError):
                r.get_json(url, attempts=3)
        self.assertEqual(sleeps, [1, 2])

    def test_get_json_handles_http_204_and_empty_body_without_json_decode_error(self):
        class FakeResponse(io.BytesIO):
            def __init__(self, body, status=200):
                super().__init__(body)
                self.status = status
            def __enter__(self): return self
            def __exit__(self, *args): self.close(); return False

        url = 'https://api.mojang.com/users/profiles/minecraft/NoSuchPlayer'
        with patch.object(r.urllib.request, 'urlopen', side_effect=lambda req, timeout=20: FakeResponse(b'', status=204)):
            self.assertIsNone(r.get_json(url, missing=True))
            with self.assertRaisesRegex(RuntimeError, 'HTTP 204'):
                r.get_json(url, missing=False)

        with patch.object(r.urllib.request, 'urlopen', side_effect=lambda req, timeout=20: FakeResponse(b'   ', status=200)):
            self.assertIsNone(r.get_json(url, missing=True))
            with self.assertRaisesRegex(RuntimeError, '空响应'):
                r.get_json(url, missing=False)

    def test_render_whitelist_prepare_server_and_whitelist_ops_skip_unresolved_offline_players(self):
        alice_id = str(uuid.uuid4())
        bedrock_id = str(uuid.UUID(int=2533274790000001))
        offline_missing = r.offline_uuid('CrackedOnly')
        offline_outage = r.offline_uuid('OutageUser')

        r.SHARED.mkdir(parents=True, exist_ok=True)
        (r.SHARED / 'whitelist.json').write_text(json.dumps([
            {'uuid': alice_id, 'name': 'Alice'},
            {'uuid': bedrock_id, 'name': '.BedrockUser'},
            {'uuid': offline_missing, 'name': 'CrackedOnly'},
            {'uuid': offline_outage, 'name': 'OutageUser'},
        ]))
        server = r.DATA / 'server'
        server.mkdir(parents=True, exist_ok=True)

        def fake_get_json(url, missing=False):
            if url.endswith('/CrackedOnly'):
                return None  # HTTP 404 / 204
            if url.endswith('/OutageUser'):
                raise RuntimeError('身份查询失败（timed out），白名单未改动')
            raise AssertionError(f'unexpected url: {url}')

        stderr_buf = io.StringIO()
        with patch.object(r, 'get_json', side_effect=fake_get_json), patch('sys.stderr', stderr_buf):
            r.prepare_server()
        rendered = {e['name']: e['uuid'] for e in json.loads((r.SHARED / 'whitelist.json').read_text())}
        self.assertEqual(rendered, {'Alice': alice_id, '.BedrockUser': bedrock_id})
        self.assertIn('[warn]', stderr_buf.getvalue())
        self.assertIn('CrackedOnly', stderr_buf.getvalue())
        self.assertIn('OutageUser', stderr_buf.getvalue())

        # whitelist remove and whitelist off must also succeed when an unresolvable offline player exists
        (r.SHARED / 'players.json').write_text(json.dumps([
            {'platform': 'java', 'name': 'Alice', 'online_uuid': alice_id},
            {'platform': 'java', 'name': 'CrackedOnly', 'uuid': offline_missing},
        ]))
        (r.SHARED / 'whitelist.json').write_text(json.dumps([
            {'uuid': alice_id, 'name': 'Alice'},
            {'uuid': offline_missing, 'name': 'CrackedOnly'},
        ]))
        with patch.object(r, 'get_json', side_effect=fake_get_json), \
                patch.object(r, 'reload_servers') as reload_mock, \
                patch('sys.stderr', io.StringIO()):
            r.whitelist('remove', 'java', 'Alice')
            r.whitelist('off')
        self.assertEqual(reload_mock.call_count, 2)
        self.assertIn('WHITE_LIST=false', (r.HOST / '.env').read_text())

    def test_set_field_and_prepare_proxy_preserve_toml_sections_and_escape_motd(self):
        plugins = r.DATA / 'plugins'
        plugins.mkdir(parents=True)
        with zipfile.ZipFile(plugins / 'floodgate.jar', 'w') as z:
            z.writestr('config.yml', 'username-prefix: "old"\nplayer-link:\n  require-link: true\n')

        velocity = r.DATA / 'velocity.toml'
        # Missing root online-mode / force-key-authentication / motd, plus a table section containing same-named key
        velocity.write_text(
            'config-version = "2.7"\n'
            'bind = "0.0.0.0:25565"\n'
            '\n'
            '[servers]\n'
            'main = "main:25565"\n'
            '\n'
            '[query]\n'
            'enabled = false\n'
            'online-mode = true\n',
            encoding='utf-8',
        )
        tricky_motd = '<hover:show_text:"Hi \\"friend\\" \\\\ path">生电群组服</hover>'
        with patch.dict(os.environ, ONLINE_MODE='false', MOTD_PROXY=tricky_motd):
            r.prepare_proxy()

        parsed = tomllib.loads(velocity.read_text(encoding='utf-8'))
        self.assertIs(parsed['online-mode'], False)
        self.assertIs(parsed['force-key-authentication'], False)
        self.assertEqual(parsed['motd'], tricky_motd)
        # Nested table key under [query] must NOT be overwritten or polluted by root insertions
        self.assertIs(parsed['query']['online-mode'], True)
        self.assertNotIn('motd', parsed['query'])
        self.assertNotIn('force-key-authentication', parsed['query'])

    def test_reload_servers_continues_after_rcon_auth_or_connection_error(self):
        calls = []

        def fake_rcon(service, command):
            calls.append((service, command))
            if service == 'main':
                raise RuntimeError('RCON 密码验证失败')
            if service == 'mirror':
                raise ConnectionRefusedError('Connection refused')
            return 'ok'

        stderr_buf = io.StringIO()
        with patch.object(r, 'rcon', side_effect=fake_rcon), patch('sys.stderr', stderr_buf):
            failed = r.reload_servers(True)

        self.assertEqual(failed, ['main', 'mirror'])
        self.assertIn(('create', 'whitelist on'), calls)
        self.assertIn(('create', 'whitelist reload'), calls)
        self.assertIn('[warn]', stderr_buf.getvalue())
        self.assertIn('main', stderr_buf.getvalue())

    def test_write_json_mode_0600_and_update_env_single_write_preserves_inode(self):
        secret_json = self.root / 'secret/config.json'
        secret_json.parent.mkdir(parents=True)
        secret_json.write_text('{"old": 1}\n')
        secret_json.chmod(0o644)

        r.write_json(secret_json, {'apikey': 'top-secret'}, mode=0o600)
        self.assertEqual(secret_json.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(secret_json.read_text()), {'apikey': 'top-secret'})
        self.assertEqual(list(secret_json.parent.glob('*.tmp')), [])

        # update_env preserves inode (for single-file bind mount /mcnet-env) and enforces 0600
        env_path = r.HOST / '.env'
        env_path.chmod(0o644)
        original_inode = env_path.stat().st_ino
        r.update_env({'ONLINE_MODE': 'false', 'WHITE_LIST': 'false'})
        self.assertEqual(env_path.stat().st_ino, original_inode)
        self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
        content = env_path.read_text()
        self.assertIn('UNRELATED=value', content)
        self.assertIn('ONLINE_MODE=false', content)
        self.assertIn('WHITE_LIST=false', content)

        # update_env creating a brand new .env sets 0600 immediately
        env_path.unlink()
        r.update_env({'ONLINE_MODE': 'true'})
        self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(env_path.read_text(), 'ONLINE_MODE=true\n')

if __name__ == '__main__': unittest.main()
