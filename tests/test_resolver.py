import ast
import hashlib
import http.client
import importlib.util
import io
from pathlib import Path
import re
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


if __name__ == '__main__':
    unittest.main()
