import ast
import hashlib
import http.client
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('resolver', ROOT / 'scripts/resolve-packages.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class _FailingStreamResponse:
    def __init__(self, first_chunk: bytes):
        self._first = first_chunk
        self._sent = False

    def read(self, size: int = -1) -> bytes:
        if not self._sent:
            self._sent = True
            return self._first
        raise http.client.IncompleteRead(self._first)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ResolverTests(unittest.TestCase):
    def test_mcdr_refreshes_from_pypi_while_plugin_pin_is_preserved(self):
        plugin = {'name': 'mirror', 'source': 'github_release', 'repo': 'owner/plugin',
                  'asset_re': r'^Mirror\.mcdr$', 'tag': 'v1.4.1'}
        release = {'tag_name': 'v1.4.1', 'assets': [
            {'name': 'Mirror.mcdr', 'browser_download_url': 'https://example.com/Mirror.mcdr'}
        ]}
        for version in ('2.16.0', '2.17.0'):
            def get(url):
                if url == 'https://pypi.org/pypi/mcdreforged/json':
                    return {'info': {'version': version}}
                self.assertEqual(url, 'https://api.github.com/repos/owner/plugin/releases/tags/v1.4.1')
                return release
            with patch.object(r, 'MCDR_PLUGINS', [plugin]), patch.object(r, 'http_get_json', side_effect=get):
                result = r.resolve_mcdr_plugins()
            self.assertEqual(result['mcdr_version'], version)
            self.assertEqual(result['mcdr_plugins'][0]['version'], 'v1.4.1')

    def test_http_get_json_retries_transient_errors_and_succeeds(self):
        url = 'https://example.com/api'
        responses = [
            urllib.error.HTTPError(url, 503, 'Service Unavailable', {}, None),
            urllib.error.HTTPError(url, 429, 'Too Many Requests', {}, None),
            TimeoutError('read timed out'),
            _FakeResponse(b'{"ok": true}'),
        ]
        sleeps = []

        def fake_urlopen(req, timeout=30):
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        with patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                patch.object(r.time, 'sleep', side_effect=sleeps.append):
            self.assertEqual(r.http_get_json(url), {'ok': True})
        self.assertEqual(sleeps, [2, 4, 8])

    def test_http_get_json_does_not_retry_client_404(self):
        url = 'https://example.com/missing'
        calls = 0

        def fake_urlopen(req, timeout=30):
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)

        with patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                patch.object(r.time, 'sleep') as sleep_mock:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                r.http_get_json(url)
        try:
            self.assertEqual(ctx.exception.code, 404)
        finally:
            ctx.exception.close()
        self.assertEqual(calls, 1)
        sleep_mock.assert_not_called()

    def test_download_one_retries_after_partial_read_and_cleans_tmp(self):
        payload = b'velocity-plugin-jar-bytes'
        digest = hashlib.sha512(payload).hexdigest()
        entry = {
            'name': 'demo',
            'filename': 'demo.jar',
            'url': 'https://example.com/demo.jar',
            'sha512': digest,
        }
        attempts = [
            _FailingStreamResponse(b'partial'),
            _FakeResponse(payload),
        ]
        sleeps = []

        def fake_urlopen(req, timeout=180):
            return attempts.pop(0)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                    patch.object(r.time, 'sleep', side_effect=sleeps.append):
                result = r._download_one(entry, tmpdir)
            self.assertEqual(result['sha512'], digest)
            self.assertEqual((Path(tmpdir) / 'demo.jar').read_bytes(), payload)
            self.assertFalse((Path(tmpdir) / 'demo.jar.tmp').exists())
        self.assertEqual(sleeps, [2])

    def test_geysermc_sha256_verified_on_download_and_stripped_from_result(self):
        payload = b'floodgate-velocity-jar-payload'
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        expected_sha512 = hashlib.sha512(payload).hexdigest()
        plugin = {
            'name': 'floodgate',
            'source': 'geysermc',
            'project': 'floodgate',
            'artifact': 'velocity',
        }

        def fake_get_json(url):
            if url == 'https://download.geysermc.org/v2/projects/floodgate':
                return {'versions': ['2.2.2', '2.2.3']}
            if url == 'https://download.geysermc.org/v2/projects/floodgate/versions/2.2.3/builds/latest':
                return {
                    'build': 123,
                    'downloads': {
                        'velocity': {
                            'name': 'floodgate-velocity.jar',
                            'sha256': expected_sha256,
                        }
                    },
                }
            raise AssertionError(f'unexpected url: {url}')

        with patch.object(r, 'PLUGINS', [plugin]), patch.object(r, 'http_get_json', side_effect=fake_get_json):
            lock = r.resolve_plugins()

        self.assertEqual(len(lock['plugins']), 1)
        self.assertEqual(lock['plugins'][0]['_sha256'], expected_sha256)
        self.assertIsNone(lock['plugins'][0]['sha512'])

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(r.urllib.request, 'urlopen', return_value=_FakeResponse(payload)):
                downloaded = r.download_all(lock, tmpdir, key='plugins')
            entry = downloaded['plugins'][0]
            self.assertEqual(entry['sha512'], expected_sha512)
            self.assertNotIn('_sha256', entry)
            self.assertEqual(set(entry), {'name', 'filename', 'url', 'sha512', 'version'})
            self.assertEqual((Path(tmpdir) / 'floodgate-velocity.jar').read_bytes(), payload)
            self.assertFalse((Path(tmpdir) / 'floodgate-velocity.jar.tmp').exists())

    def test_download_one_rejects_sha256_mismatch_and_cleans_tmp(self):
        payload = b'tampered-floodgate-bytes'
        entry = {
            'name': 'floodgate',
            'filename': 'floodgate-velocity.jar',
            'url': 'https://download.geysermc.org/v2/projects/floodgate/versions/2.2.3/builds/123/downloads/velocity',
            'sha512': None,
            'version': '2.2.3-b123',
            '_sha256': '0' * 64,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(r.urllib.request, 'urlopen', return_value=_FakeResponse(payload)):
                with self.assertRaisesRegex(RuntimeError, 'sha256 mismatch'):
                    r._download_one(entry, tmpdir)
            self.assertFalse((Path(tmpdir) / 'floodgate-velocity.jar').exists())
            self.assertFalse((Path(tmpdir) / 'floodgate-velocity.jar.tmp').exists())

    def test_main_plugins_json_omits_internal_sha256_with_and_without_download(self):
        payload = b'floodgate-cli-test-bytes'
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        expected_sha512 = hashlib.sha512(payload).hexdigest()
        plugin = {
            'name': 'floodgate',
            'source': 'geysermc',
            'project': 'floodgate',
            'artifact': 'velocity',
        }

        def fake_get_json(url):
            if url.endswith('/projects/floodgate'):
                return {'versions': ['2.2.3']}
            return {
                'build': 45,
                'downloads': {
                    'velocity': {
                        'name': 'floodgate-velocity.jar',
                        'sha256': expected_sha256,
                    }
                },
            }

        # Without --download
        stdout_no_dl = io.StringIO()
        with patch.object(r, 'load_registry'), \
                patch.object(r, 'PLUGINS', [plugin]), \
                patch.object(r, 'http_get_json', side_effect=fake_get_json), \
                patch.object(sys, 'argv', ['resolve-packages.py', '--kind', 'plugins']), \
                patch.object(sys, 'stdout', stdout_no_dl):
            r.main()
        parsed_no_dl = json.loads(stdout_no_dl.getvalue())
        self.assertNotIn('_sha256', parsed_no_dl['plugins'][0])
        self.assertEqual(set(parsed_no_dl['plugins'][0]), {'name', 'filename', 'url', 'sha512', 'version'})
        self.assertIsNone(parsed_no_dl['plugins'][0]['sha512'])

        # With --download
        with tempfile.TemporaryDirectory() as tmpdir:
            stdout_dl = io.StringIO()
            with patch.object(r, 'load_registry'), \
                    patch.object(r, 'PLUGINS', [plugin]), \
                    patch.object(r, 'http_get_json', side_effect=fake_get_json), \
                    patch.object(r.urllib.request, 'urlopen', return_value=_FakeResponse(payload)), \
                    patch.object(sys, 'argv', ['resolve-packages.py', '--kind', 'plugins', '--download', tmpdir]), \
                    patch.object(sys, 'stdout', stdout_dl):
                r.main()
            parsed_dl = json.loads(stdout_dl.getvalue())
            self.assertNotIn('_sha256', parsed_dl['plugins'][0])
            self.assertEqual(set(parsed_dl['plugins'][0]), {'name', 'filename', 'url', 'sha512', 'version'})
            self.assertEqual(parsed_dl['plugins'][0]['sha512'], expected_sha512)
            self.assertEqual((Path(tmpdir) / 'floodgate-velocity.jar').read_bytes(), payload)

    def test_dockerfiles_use_buildplatform_for_artifact_stages_and_valid_python(self):
        proxy_df = (ROOT / 'proxy/Dockerfile').read_text(encoding='utf-8')
        base_df = (ROOT / 'base/Dockerfile').read_text(encoding='utf-8')

        self.assertIn('FROM --platform=$BUILDPLATFORM azul/zulu-openjdk:25-jre-headless AS builder', proxy_df)
        self.assertIn('FROM builder AS velocity', proxy_df)
        self.assertIn('FROM builder AS plugins', proxy_df)
        self.assertIn('FROM --platform=$BUILDPLATFORM azul/zulu-openjdk:25-jre-headless AS builder', base_df)
        self.assertIn('FROM builder AS packages', base_df)

        m = re.search(r"RUN python3 - <<'PY'\n(.*?)\nPY\n", proxy_df, re.S)
        self.assertIsNotNone(m)
        ast.parse(m.group(1))

    def test_github_release_plugin_without_mc_group_picks_newest_release(self):
        plugin = {
            'name': 'custom-velocity-plugin',
            'source': 'github_release',
            'repo': 'owner/custom-plugin',
            'asset_re': r'^CustomPlugin-v[\d.]+\.jar$',
        }
        releases = [
            {
                'tag_name': 'v2.0.0-rc1',
                'prerelease': False,
                'draft': False,
                'published_at': '2026-06-01T00:00:00Z',
                'assets': [
                    {'name': 'CustomPlugin-v2.0.0.jar', 'browser_download_url': 'https://example.com/rc.jar'},
                ],
            },
            {
                'tag_name': 'v1.1.0',
                'prerelease': False,
                'draft': False,
                'published_at': '2026-04-01T00:00:00Z',
                'assets': [
                    {'name': 'CustomPlugin-v1.1.0.jar', 'browser_download_url': 'https://example.com/v1.1.0.jar'},
                ],
            },
            {
                'tag_name': 'v1.2.0',
                'prerelease': False,
                'draft': False,
                'published_at': '2026-05-01T00:00:00Z',
                'assets': [
                    {'name': 'CustomPlugin-v1.2.0.jar', 'browser_download_url': 'https://example.com/v1.2.0.jar'},
                ],
            },
        ]

        with patch.object(r, 'PLUGINS', [plugin]), patch.object(r, 'http_get_json', return_value=releases):
            lock = r.resolve_plugins()

        self.assertEqual(lock['loader'], 'velocity')
        self.assertEqual(len(lock['plugins']), 1)
        self.assertEqual(lock['plugins'][0], {
            'name': 'custom-velocity-plugin',
            'filename': 'CustomPlugin-v1.2.0.jar',
            'url': 'https://example.com/v1.2.0.jar',
            'sha512': None,
            'version': 'v1.2.0',
        })

    def test_github_release_mods_with_mc_group_and_empty_mc_guard(self):
        self.assertFalse(r.is_release_mc(''))
        mod_gh = {
            'name': 'fabric-carpet',
            'source': 'github_release',
            'repo': 'gnembon/fabric-carpet',
            'asset_re': r'^fabric-carpet-(?P<mc>\d+(?:\.\d+){1,2})\+v\d+\.jar$',
            'fuzzy': True,
        }
        mod_mr = {
            'name': 'fabric-api',
            'source': 'modrinth',
            'project': 'fabric-api',
        }
        gh_releases = [
            {
                'tag_name': '1.4.180',
                'prerelease': False,
                'draft': False,
                'published_at': '2026-03-01T00:00:00Z',
                'assets': [
                    {'name': 'fabric-carpet-1.21.4+v250101.jar', 'browser_download_url': 'https://example.com/carpet-1.21.4.jar'},
                    {'name': 'fabric-carpet-1.21+v250101.jar', 'browser_download_url': 'https://example.com/carpet-1.21.jar'},
                ],
            }
        ]
        mr_versions = [
            {
                'version_type': 'release',
                'version_number': '0.115.0',
                'date_published': '2026-03-02T00:00:00Z',
                'game_versions': ['1.21.4', '1.21.5'],
                'files': [{
                    'primary': True,
                    'filename': 'fabric-api-0.115.0.jar',
                    'url': 'https://example.com/fapi.jar',
                    'hashes': {'sha512': 'a' * 128},
                }],
            }
        ]

        def fake_get_json(url):
            if 'api.github.com' in url:
                return gh_releases
            return mr_versions

        with patch.object(r, 'MODS', [mod_gh, mod_mr]), patch.object(r, 'http_get_json', side_effect=fake_get_json):
            per_mod, optional = r.collect(workers=2)
            r.expand_fuzzy(per_mod)
            mc = r.pick_mc(per_mod, optional, pin=None)
            lock = r.build_lock(per_mod, optional, mc, fill_hash=False)

        self.assertEqual(mc, '1.21.5')
        by_name = {entry['name']: entry for entry in lock['mods']}
        self.assertEqual(by_name['fabric-carpet']['filename'], 'fabric-carpet-1.21+v250101.jar')
        self.assertEqual(by_name['fabric-api']['filename'], 'fabric-api-0.115.0.jar')


if __name__ == '__main__':
    unittest.main()
