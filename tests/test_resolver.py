import ast
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('resolver', ROOT / 'scripts/resolve-packages.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

plugin_spec = importlib.util.spec_from_file_location('install_mcdr_plugins', ROOT / 'base/install-mcdr-plugins.py')
install_plugins = importlib.util.module_from_spec(plugin_spec)
plugin_spec.loader.exec_module(install_plugins)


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

    def test_download_one_validates_filename_containment_and_https_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for bad_name in ('', '.', '..', '../evil.jar', 'sub/evil.jar', 'sub\\evil.jar', '/abs/evil.jar', 'C:evil.jar', 'bad\x00.jar'):
                entry = {'name': 'bad', 'filename': bad_name, 'url': 'https://example.com/a.jar', 'sha512': None}
                with self.assertRaises(ValueError, msg=f'expected failure for filename {bad_name!r}'):
                    r._download_one(entry, tmpdir)

            for bad_url in ('', 'http://example.com/a.jar', 'file:///etc/passwd', 'ftp://example.com/a.jar', 'https:///nohost.jar'):
                entry = {'name': 'bad', 'filename': 'ok.jar', 'url': bad_url, 'sha512': None}
                with self.assertRaises(ValueError, msg=f'expected failure for url {bad_url!r}'):
                    r._download_one(entry, tmpdir)

            # Pre-existing symlink escaping out_dir must be rejected
            outside = Path(tmpdir).parent / 'outside-target.jar'
            escape_link = Path(tmpdir) / 'escape.jar'
            escape_link.symlink_to(outside)
            entry = {'name': 'escape', 'filename': 'escape.jar', 'url': 'https://example.com/a.jar', 'sha512': None}
            with self.assertRaises(ValueError):
                r._download_one(entry, tmpdir)

    def test_download_all_rejects_duplicate_filenames_before_network_io(self):
        lock = {
            'mods': [
                {'name': 'mod-a', 'filename': 'same.jar', 'url': 'https://example.com/a.jar', 'sha512': None},
                {'name': 'mod-b', 'filename': 'same.jar', 'url': 'https://example.com/b.jar', 'sha512': None},
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(r.urllib.request, 'urlopen') as urlopen_mock:
            with self.assertRaisesRegex(ValueError, 'duplicate filename'):
                r.download_all(lock, tmpdir, key='mods')
            urlopen_mock.assert_not_called()

    def test_download_one_uses_unique_temp_files_and_atomic_replace(self):
        payload_a = b'payload-a-bytes'
        payload_b = b'payload-b-bytes'
        seen_tmps = []
        orig_mkstemp = r.tempfile.mkstemp

        def tracking_mkstemp(*args, **kwargs):
            fd, path = orig_mkstemp(*args, **kwargs)
            seen_tmps.append(path)
            return fd, path

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(r.tempfile, 'mkstemp', side_effect=tracking_mkstemp), \
                    patch.object(r.urllib.request, 'urlopen', side_effect=[_FakeResponse(payload_a), _FakeResponse(payload_b)]):
                res_a = r._download_one({'name': 'a', 'filename': 'a.jar', 'url': 'https://example.com/a.jar', 'sha512': None}, tmpdir)
                res_b = r._download_one({'name': 'b', 'filename': 'b.jar', 'url': 'https://example.com/b.jar', 'sha512': None}, tmpdir)

            self.assertEqual(len(seen_tmps), 2)
            self.assertNotEqual(seen_tmps[0], seen_tmps[1])
            self.assertEqual(Path(seen_tmps[0]).parent.resolve(), Path(tmpdir).resolve())
            self.assertEqual(list(Path(tmpdir).glob('*.tmp')), [])
            self.assertEqual((Path(tmpdir) / 'a.jar').read_bytes(), payload_a)
            self.assertEqual((Path(tmpdir) / 'b.jar').read_bytes(), payload_b)
            self.assertEqual((Path(tmpdir) / 'a.jar').stat().st_mode & 0o777, 0o644)
            self.assertEqual(res_a['sha512'], hashlib.sha512(payload_a).hexdigest())
            self.assertEqual(res_b['sha512'], hashlib.sha512(payload_b).hexdigest())

    def test_http_get_json_sends_github_token_only_to_api_github_com(self):
        captured = []

        def fake_urlopen(req, timeout=30):
            captured.append((req.full_url, dict(req.header_items())))
            return _FakeResponse(b'{}')

        with patch.dict(os.environ, {'GITHUB_TOKEN': 'tok-primary', 'GH_TOKEN': 'tok-fallback'}, clear=False), \
                patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen):
            r.http_get_json('https://api.github.com/repos/o/r/releases')
            r.http_get_json('https://api.modrinth.com/v2/project/x/version')
            r.http_get_json('https://evil.api.github.com/repos/o/r/releases')

        self.assertEqual(captured[0][1].get('Authorization'), 'Bearer tok-primary')
        self.assertNotIn('Authorization', captured[1][1])
        self.assertNotIn('Authorization', captured[2][1])

        captured.clear()
        with patch.dict(os.environ, {'GITHUB_TOKEN': '', 'GH_TOKEN': 'tok-fallback'}, clear=False), \
                patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen):
            r.http_get_json('https://api.github.com/repos/o/r/releases')
        self.assertEqual(captured[0][1].get('Authorization'), 'Bearer tok-fallback')

    def test_retry_http_handles_github_403_rate_limit_and_not_plain_403(self):
        url = 'https://api.github.com/repos/o/r/releases'
        now = 1_700_000_000.0
        responses = [
            urllib.error.HTTPError(url, 403, 'rate limit', {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(int(now + 12))}, None),
            urllib.error.HTTPError(url, 403, 'secondary rate limit', {'Retry-After': '7'}, None),
            urllib.error.HTTPError(url, 403, 'rate limit no reset', {'X-RateLimit-Remaining': '0'}, None),
            _FakeResponse(b'{"ok": true}'),
        ]
        sleeps = []

        def fake_urlopen(req, timeout=30):
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        with patch.object(r.urllib.request, 'urlopen', side_effect=fake_urlopen), \
                patch.object(r.time, 'time', return_value=now), \
                patch.object(r.time, 'sleep', side_effect=sleeps.append):
            self.assertEqual(r.http_get_json(url), {'ok': True})
        self.assertEqual(sleeps, [12.0, 7.0, 8])

        # Plain 403 without rate-limit headers must fail immediately
        calls = 0

        def plain_403(req, timeout=30):
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(url, 403, 'Forbidden', {}, None)

        with patch.object(r.urllib.request, 'urlopen', side_effect=plain_403), \
                patch.object(r.time, 'sleep') as sleep_mock:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                r.http_get_json(url)
        try:
            self.assertEqual(ctx.exception.code, 403)
        finally:
            ctx.exception.close()
        self.assertEqual(calls, 1)
        sleep_mock.assert_not_called()

    def test_github_asset_digest_verified_for_mods_and_mcdr_plugins(self):
        payload = b'github-release-jar-bytes'
        sha256 = hashlib.sha256(payload).hexdigest()
        mod = {
            'name': 'fabric-carpet',
            'source': 'github_release',
            'repo': 'gnembon/fabric-carpet',
            'asset_re': r'^fabric-carpet-(?P<mc>\d+(?:\.\d+){1,2})\+v\d+\.jar$',
        }
        releases = [
            {
                'tag_name': '1.4.180',
                'prerelease': False,
                'draft': False,
                'published_at': '2026-04-01T00:00:00Z',
                'assets': [{
                    'name': 'fabric-carpet-1.21.5+v250101.jar',
                    'browser_download_url': 'https://example.com/carpet.jar',
                    'digest': f'sha256:{sha256}',
                }],
            }
        ]
        with patch.object(r, 'MODS', [mod]), patch.object(r, 'http_get_json', return_value=releases):
            per_mod, optional = r.collect(workers=1)
            lock = r.build_lock(per_mod, optional, '1.21.5', fill_hash=False)
        self.assertEqual(lock['mods'][0]['_sha256'], sha256)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(r.urllib.request, 'urlopen', return_value=_FakeResponse(payload)):
                downloaded = r.download_all(lock, tmpdir, key='mods')
            self.assertNotIn('_sha256', downloaded['mods'][0])
            with patch.object(r.urllib.request, 'urlopen', return_value=_FakeResponse(b'tampered')):
                with self.assertRaisesRegex(RuntimeError, 'sha256 mismatch'):
                    r.download_all(lock, tmpdir, key='mods')

        # Malformed sha256 digest fails closed
        bad_release = [{
            'tag_name': '1.4.181',
            'prerelease': False,
            'draft': False,
            'published_at': '2026-04-02T00:00:00Z',
            'assets': [{
                'name': 'fabric-carpet-1.21.5+v250102.jar',
                'browser_download_url': 'https://example.com/carpet2.jar',
                'digest': 'sha256:not-valid-hex',
            }],
        }]
        with patch.object(r, 'http_get_json', return_value=bad_release):
            with self.assertRaises(ValueError):
                r.fetch_github(mod)

    def test_mcdr_plugins_filter_unstable_pick_newest_published_and_allow_pinned_prerelease(self):
        unpinned = {
            'name': 'prime-backup',
            'source': 'github_release',
            'repo': 'TISUnion/PrimeBackup',
            'asset_re': r'^PrimeBackup-v[\d.]+\.pyz$',
        }
        pinned = {
            'name': 'mirror-mcsmcdr',
            'source': 'github_release',
            'repo': 'LazyAlienServer/MirrorMcsmcdR',
            'tag': 'v1.4.1-rc1',
            'asset_re': r'^MirrorMcsmcdR-v[\d.]+.*\.mcdr$',
        }
        pb_sha = 'a' * 64
        mirror_sha = 'b' * 64

        def fake_get_json(url):
            if url == 'https://pypi.org/pypi/mcdreforged/json':
                return {'info': {'version': '2.17.0'}}
            if 'PrimeBackup/releases?' in url:
                return [
                    {
                        'tag_name': 'v2.0.0-beta1',
                        'prerelease': False,
                        'draft': False,
                        'published_at': '2026-06-01T00:00:00Z',
                        'assets': [{'name': 'PrimeBackup-v2.0.0.pyz', 'browser_download_url': 'https://example.com/beta.pyz'}],
                    },
                    {
                        'tag_name': 'v1.1.0',
                        'prerelease': False,
                        'draft': False,
                        'published_at': '2026-04-01T00:00:00Z',
                        'assets': [{'name': 'PrimeBackup-v1.1.0.pyz', 'browser_download_url': 'https://example.com/1.1.0.pyz'}],
                    },
                    {
                        'tag_name': 'v1.2.0',
                        'prerelease': False,
                        'draft': False,
                        'published_at': '2026-05-01T00:00:00Z',
                        'assets': [{
                            'name': 'PrimeBackup-v1.2.0.pyz',
                            'browser_download_url': 'https://example.com/1.2.0.pyz',
                            'digest': f'sha256:{pb_sha}',
                        }],
                    },
                ]
            if url.endswith('/releases/tags/v1.4.1-rc1'):
                return {
                    'tag_name': 'v1.4.1-rc1',
                    'prerelease': True,
                    'draft': False,
                    'published_at': '2026-03-01T00:00:00Z',
                    'assets': [{
                        'name': 'MirrorMcsmcdR-v1.4.1-rc1.mcdr',
                        'browser_download_url': 'https://example.com/mirror.mcdr',
                        'digest': f'sha256:{mirror_sha}',
                    }],
                }
            raise AssertionError(f'unexpected url: {url}')

        with patch.object(r, 'MCDR_PLUGINS', [unpinned, pinned]), patch.object(r, 'http_get_json', side_effect=fake_get_json):
            result = r.resolve_mcdr_plugins()

        by_name = {entry['name']: entry for entry in result['mcdr_plugins']}
        self.assertEqual(by_name['prime-backup']['version'], 'v1.2.0')
        self.assertEqual(by_name['prime-backup']['_sha256'], pb_sha)
        self.assertEqual(by_name['mirror-mcsmcdr']['version'], 'v1.4.1-rc1')
        self.assertEqual(by_name['mirror-mcsmcdr']['_sha256'], mirror_sha)

    def test_fetch_geysermc_fails_closed_when_sha256_missing_or_empty(self):
        for bad_download in (
            {'name': 'floodgate-velocity.jar'},
            {'name': 'floodgate-velocity.jar', 'sha256': ''},
            {'name': 'floodgate-velocity.jar', 'sha256': None},
            {'name': 'floodgate-velocity.jar', 'sha256': 'not-hex'},
        ):
            def fake_get_json(url, dl=bad_download):
                if url.endswith('/projects/floodgate'):
                    return {'versions': ['2.2.3']}
                return {'build': 99, 'downloads': {'velocity': dl}}

            with patch.object(r, 'http_get_json', side_effect=fake_get_json):
                with self.assertRaisesRegex(RuntimeError, 'missing valid sha256'):
                    r.fetch_geysermc('floodgate', 'velocity')


class InstallMcdrPluginsTests(unittest.TestCase):
    def _make_plugin(self, path: Path, plugin_id: str, requirements: str | None = None) -> Path:
        with zipfile.ZipFile(path, 'w') as zf:
            zf.writestr('mcdreforged.plugin.json', json.dumps({'id': plugin_id, 'version': '1.0.0', 'entrypoint': plugin_id}))
            zf.writestr(f'{plugin_id}/__init__.py', 'VALUE = 1\n')
            if requirements is not None:
                zf.writestr('requirements.txt', requirements)
        return path

    def test_sanitize_requirements_accepts_valid_and_rejects_pip_cli_options(self):
        valid = """
        # comment line
        psutil>=5.9.0  # inline comment
        pydantic[email]>=2.0,<3.0; python_version >= "3.10"
        ruamel.yaml~=0.18.0
        typing_extensions==4.12.2
        """
        self.assertEqual(
            install_plugins.sanitize_requirements(valid),
            [
                'psutil>=5.9.0',
                'pydantic[email]>=2.0,<3.0; python_version >= "3.10"',
                'ruamel.yaml~=0.18.0',
                'typing_extensions==4.12.2',
            ],
        )

        dangerous_lines = [
            '--index-url https://evil.example/simple',
            '--extra-index-url=https://evil.example/simple',
            '--find-links /tmp/wheels',
            '-f https://evil.example/wheels',
            '-r other.txt',
            '-e git+https://evil.example/repo.git',
            '-i https://evil.example/simple',
            '--trusted-host evil.example',
            'requests --index-url https://evil.example/simple',
            'requests @ https://evil.example/evil.whl',
            'https://evil.example/evil.whl',
            './local.whl',
            'requests \\',
        ]
        for line in dangerous_lines:
            with self.assertRaises(ValueError, msg=f'expected rejection for {line!r}'):
                install_plugins.sanitize_requirements(line)

    def test_extract_requirements_and_validate_only_modes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            plugins_dir = root / 'plugins'
            plugins_dir.mkdir()
            self._make_plugin(plugins_dir / 'demo.mcdr', 'demo_plug', 'zstandard>=0.22.0\n# comment\n')
            self._make_plugin(plugins_dir / 'empty.mcdr', 'empty_plug', None)

            out_req = root / 'requirements.txt'
            install_plugins.main(['--extract-requirements', str(out_req), str(plugins_dir)])
            self.assertEqual(out_req.read_text(encoding='utf-8'), 'zstandard>=0.22.0\n')

            # --validate-only must never call pip install
            calls = []
            orig_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                calls.append(cmd)
                return orig_run(cmd, *args, **kwargs)

            with patch.object(install_plugins.subprocess, 'run', side_effect=spy_run):
                install_plugins.main(['--validate-only', str(plugins_dir)])
            self.assertEqual(len(calls), 2)
            self.assertFalse(any('pip' in cmd for cmd in calls))

            # Default mode with no requirements skips pip install
            no_req_dir = root / 'no-req-plugins'
            no_req_dir.mkdir()
            self._make_plugin(no_req_dir / 'empty.mcdr', 'empty_plug', '# only comment\n')
            calls.clear()
            with patch.object(install_plugins.subprocess, 'run', side_effect=spy_run):
                install_plugins.main([str(no_req_dir)])
            self.assertEqual(len(calls), 1)
            self.assertFalse(any('pip' in cmd for cmd in calls))

            # Poisoned plugin fails extraction
            poison_dir = root / 'poison'
            poison_dir.mkdir()
            self._make_plugin(poison_dir / 'evil.mcdr', 'evil_plug', '--extra-index-url https://evil.example/simple\nrequests\n')
            with self.assertRaises(ValueError):
                install_plugins.main(['--extract-requirements', str(out_req), str(poison_dir)])

    def test_base_dockerfile_hardening(self):
        base_df = (ROOT / 'base/Dockerfile').read_text(encoding='utf-8')
        self.assertIn('install-mcdr-plugins.py --extract-requirements /resolved/requirements.txt /resolved/mcdr-plugins', base_df)
        self.assertIn('install-mcdr-plugins.py --validate-only /opt/server/mcdr-plugins', base_df)
        self.assertIn('if [ -s /build/requirements.txt ]; then', base_df)
        self.assertIn("zipfile.ZipFile('/fabric/fabric-server-launch.jar')", base_df)
        self.assertIn('META-INF/MANIFEST.MF', base_df)
        self.assertNotIn('github.com/OWNER/', base_df)
        self.assertIn('org.opencontainers.image.source="https://github.com/abwuge/minecraft-server"', base_df)


if __name__ == '__main__':
    unittest.main()
