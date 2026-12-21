import ast
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).parents[1]


def _find_envsubst() -> str | None:
    found = shutil.which('envsubst')
    if found:
        return found
    for candidate in ('/opt/homebrew/bin/envsubst', '/usr/local/bin/envsubst', '/usr/bin/envsubst'):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _extract_healthcheck_code(dockerfile_path: Path) -> str:
    text = dockerfile_path.read_text(encoding='utf-8')
    match = re.search(r'HEALTHCHECK[^\n]*\\\n\s*CMD\s+python3\s+-c\s+"([^"]+)"', text)
    if not match:
        raise AssertionError(f'HEALTHCHECK python3 -c not found in {dockerfile_path}')
    return match.group(1)


class DockerfileHardeningTests(unittest.TestCase):
    def _load_proxy_velocity_helpers(self):
        proxy_df = (ROOT / 'proxy/Dockerfile').read_text(encoding='utf-8')
        m = re.search(r"RUN python3 - <<'PY'\n(.*?)\nPY\n", proxy_df, re.S)
        self.assertIsNotNone(m)
        tree = ast.parse(m.group(1))
        # Extract imports, constants, and function defs without executing top-level network calls
        selected = [
            node for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.Assign))
            and not (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(t, ast.Name) and t.id in ('meta', 'group', 'version', 'builds', 'b', 'dl')
                    for t in node.targets
                )
            )
        ]
        mod = ast.Module(body=selected, type_ignores=[])
        ns = {}
        exec(compile(mod, 'proxy/Dockerfile', 'exec'), ns)
        return ns

    def test_proxy_velocity_version_key_handles_non_numeric_suffixes(self):
        ns = self._load_proxy_velocity_helpers()
        version_key = ns['version_key']
        versions = ['3.4.0', '3.5.0-SNAPSHOT', '3.5.0rc1', '3.5.0', '3.10.0-SNAPSHOT', 'experimental']
        ordered = sorted(versions, key=version_key)
        self.assertEqual(ordered[0], 'experimental')
        self.assertEqual(ordered[1], '3.4.0')
        self.assertEqual(set(ordered[2:4]), {'3.5.0-SNAPSHOT', '3.5.0rc1'})
        self.assertEqual(ordered[4], '3.5.0')
        self.assertEqual(ordered[5], '3.10.0-SNAPSHOT')
        self.assertEqual(max(['3.4.0', '3.5.0-SNAPSHOT'], key=version_key), '3.5.0-SNAPSHOT')
        self.assertEqual(max(['3.5.0-SNAPSHOT', '3.5.0'], key=version_key), '3.5.0')

    def test_proxy_velocity_download_fails_closed_without_valid_sha256(self):
        ns = self._load_proxy_velocity_helpers()
        download_jar = ns['download_jar']

        for bad_dl in (
            {'name': 'velocity.jar', 'url': 'https://example.com/velocity.jar'},
            {'name': 'velocity.jar', 'url': 'https://example.com/velocity.jar', 'checksums': {}},
            {'name': 'velocity.jar', 'url': 'https://example.com/velocity.jar', 'checksums': {'sha256': ''}},
            {'name': 'velocity.jar', 'url': 'https://example.com/velocity.jar', 'checksums': {'sha256': None}},
            {'name': 'velocity.jar', 'url': 'https://example.com/velocity.jar', 'checksums': {'sha256': 'xyz'}},
        ):
            ns['dl'] = bad_dl
            with self.assertRaisesRegex(RuntimeError, 'missing or invalid sha256'):
                download_jar()

        # Verify valid sha256 mismatch also raises and cleans up tmp file
        payload = b'velocity-jar-bytes'
        ns['dl'] = {
            'name': 'velocity.jar',
            'url': 'https://example.com/velocity.jar',
            'checksums': {'sha256': '0' * 64},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_open = open
            tmp_target = os.path.join(tmpdir, 'velocity.jar.tmp')
            final_target = os.path.join(tmpdir, 'velocity.jar')

            class _Resp(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *args): self.close(); return False

            def map_path(p):
                if p == '/opt/velocity.jar.tmp':
                    return tmp_target
                if p == '/opt/velocity.jar':
                    return final_target
                return p

            def fake_open(path, mode='r', *args, **kwargs):
                return orig_open(map_path(path), mode, *args, **kwargs)

            real_urllib_request = ns['urllib'].request
            ns['urllib'] = SimpleNamespace(
                request=SimpleNamespace(
                    Request=real_urllib_request.Request,
                    urlopen=lambda req, timeout=180: _Resp(payload),
                )
            )
            ns['open'] = fake_open
            ns['os'] = SimpleNamespace(
                path=SimpleNamespace(exists=lambda p: os.path.exists(map_path(p))),
                unlink=lambda p: os.unlink(map_path(p)),
                replace=lambda src, dst: os.replace(map_path(src), map_path(dst)),
            )
            with self.assertRaisesRegex(RuntimeError, 'sha256 mismatch'):
                download_jar()
            self.assertFalse(os.path.exists(tmp_target))
            self.assertFalse(os.path.exists(final_target))

            # Matching sha256 succeeds and atomically replaces velocity.jar
            ns['dl']['checksums']['sha256'] = hashlib.sha256(payload).hexdigest()
            download_jar()
            self.assertFalse(os.path.exists(tmp_target))
            self.assertEqual(Path(final_target).read_bytes(), payload)

    def test_proxy_and_server_dockerfiles_expose_ports_and_healthcheck_without_ipv6(self):
        proxy_df = (ROOT / 'proxy/Dockerfile').read_text(encoding='utf-8')
        self.assertRegex(proxy_df, r'EXPOSE\s+.*25565.*19132/udp')

        listening_tcp = (
            '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'
            '   0: 00000000:63DD 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 12345\n'
        )
        non_listening_tcp = (
            '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'
            '   0: 00000000:63DD 00000000:0000 01 00000000:00000000 00:00000000 00000000     0        0 12345\n'
        )

        for rel in ('proxy/Dockerfile', 'shared/Dockerfile.server'):
            code = _extract_healthcheck_code(ROOT / rel)
            self.assertIn('.exists()', code)
            with tempfile.TemporaryDirectory() as tmpdir:
                tcp_path = Path(tmpdir) / 'tcp'
                missing_tcp6 = Path(tmpdir) / 'tcp6-missing'
                rewritten = code.replace('/proc/net/tcp6', str(missing_tcp6)).replace('/proc/net/tcp', str(tcp_path))

                # IPv4-only host with listening socket -> exit 0
                tcp_path.write_text(listening_tcp, encoding='utf-8')
                res = subprocess.run([sys.executable, '-c', rewritten], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, msg=f'{rel} failed healthy IPv4-only check: {res.stderr}')

                # IPv4-only host without listening socket -> exit 1 (no FileNotFoundError)
                tcp_path.write_text(non_listening_tcp, encoding='utf-8')
                res = subprocess.run([sys.executable, '-c', rewritten], capture_output=True, text=True)
                self.assertEqual(res.returncode, 1, msg=f'{rel} should fail when not listening')
                self.assertEqual(res.stderr, '')


class EntrypointAndTemplateTests(unittest.TestCase):
    def test_create_server_properties_sets_network_compression_threshold_minus_one(self):
        for server in ('main', 'mirror', 'create'):
            content = (ROOT / f'config/{server}/server.properties.tmpl').read_text(encoding='utf-8')
            self.assertIn('network-compression-threshold=-1', content.splitlines(), msg=f'{server} missing setting')

    def test_proxy_entrypoint_escapes_motd_toml_whitelists_envsubst_and_renders_atomically(self):
        envsubst_bin = _find_envsubst()
        self.assertIsNotNone(envsubst_bin, 'envsubst binary is required to test entrypoint rendering')

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data = root / 'data'
            opt = root / 'opt'
            bin_dir = root / 'bin'
            (data / 'plugins').mkdir(parents=True)
            (opt / 'plugins').mkdir(parents=True)
            (opt / 'templates').mkdir(parents=True)
            bin_dir.mkdir()

            tpl = (ROOT / 'config/proxy/velocity.toml.tmpl').read_text(encoding='utf-8')
            # Inject an extra unrelated placeholder to verify envsubst whitelist blocks expansion
            (opt / 'templates' / 'velocity.toml.tmpl').write_text(
                tpl + '\n# untouched = "${UNRELATED_SECRET}"\n',
                encoding='utf-8',
            )
            runtime_stub = root / 'runtime.py'
            runtime_stub.write_text('import sys\nassert sys.argv[1] == "prepare-proxy"\n')

            (bin_dir / 'java').write_text('#!/usr/bin/env bash\nexit 0\n')
            (bin_dir / 'java').chmod(0o755)
            os.symlink(envsubst_bin, bin_dir / 'envsubst')

            tricky_motd = 'Hello "Velocity" \\ <green>Server</green>\tLine1\nLine2'
            env = os.environ.copy()
            env.update(
                PATH=f"{bin_dir}:{env.get('PATH', '')}",
                MCNET_DATA_DIR=str(data),
                MCNET_OPT_PROXY_DIR=str(opt),
                MCNET_RUNTIME_PY=str(runtime_stub),
                MOTD_PROXY=tricky_motd,
                VELOCITY_FORWARDING_SECRET='secret-value',
                UNRELATED_SECRET='MUST-NOT-LEAK',
            )
            subprocess.run(['bash', str(ROOT / 'proxy/entrypoint.sh')], env=env, check=True, capture_output=True, text=True)

            rendered = (data / 'velocity.toml').read_text(encoding='utf-8')
            parsed = tomllib.loads(rendered)
            self.assertEqual(parsed['motd'], tricky_motd)
            self.assertIn('${UNRELATED_SECRET}', rendered)
            self.assertNotIn('MUST-NOT-LEAK', rendered)
            self.assertEqual(list(data.glob('.velocity.toml.tmp.*')), [])

            # Atomic failure check: if envsubst fails mid-write, target file is not created and tmp is cleaned up
            (data / 'velocity.toml').unlink()
            (bin_dir / 'envsubst').unlink()
            (bin_dir / 'envsubst').write_text('#!/usr/bin/env bash\necho "partial"\nexit 1\n')
            (bin_dir / 'envsubst').chmod(0o755)
            failed = subprocess.run(['bash', str(ROOT / 'proxy/entrypoint.sh')], env=env, capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((data / 'velocity.toml').exists())
            self.assertEqual(list(data.glob('.velocity.toml.tmp.*')), [])

    def test_shared_entrypoint_whitelists_envsubst_sets_0600_on_secrets_and_renders_atomically(self):
        envsubst_bin = _find_envsubst()
        self.assertIsNotNone(envsubst_bin, 'envsubst binary is required to test entrypoint rendering')

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data = root / 'data'
            server = data / 'server'
            opt = root / 'opt'
            bin_dir = root / 'bin'
            (opt / 'mcdr-plugins').mkdir(parents=True)
            (opt / 'templates').mkdir(parents=True)
            bin_dir.mkdir()

            mcdr_tpl = (ROOT / 'base/mcdr/config.yml.tmpl').read_text(encoding='utf-8')
            (opt / 'mcdr-config.yml.tmpl').write_text(mcdr_tpl + '# keep=${RCON_PASSWORD}\n', encoding='utf-8')
            props_tpl = (ROOT / 'config/create/server.properties.tmpl').read_text(encoding='utf-8')
            (opt / 'templates' / 'server.properties.tmpl').write_text(
                props_tpl + '# keep=${VELOCITY_FORWARDING_SECRET}\n',
                encoding='utf-8',
            )
            fp_tpl = (ROOT / 'config/create/fabricproxy-lite.toml.tmpl').read_text(encoding='utf-8')
            (opt / 'templates' / 'fabricproxy-lite.toml.tmpl').write_text(
                fp_tpl + '# keep=${RCON_PASSWORD}\n',
                encoding='utf-8',
            )
            (opt / 'fabric-server-launch.jar').write_bytes(b'launcher')
            for d in ('.fabric', 'libraries', 'versions'):
                (opt / d).mkdir()

            runtime_stub = root / 'runtime.py'
            runtime_stub.write_text('import sys\nassert sys.argv[1] == "prepare-server"\n')
            (bin_dir / 'mcdreforged').write_text('#!/usr/bin/env bash\nexit 0\n')
            (bin_dir / 'mcdreforged').chmod(0o755)
            os.symlink(envsubst_bin, bin_dir / 'envsubst')

            env = os.environ.copy()
            env.update(
                PATH=f"{bin_dir}:{env.get('PATH', '')}",
                MCNET_DATA_DIR=str(data),
                MCNET_OPT_SERVER_DIR=str(opt),
                MCNET_RUNTIME_PY=str(runtime_stub),
                XMS='1G',
                XMX='2G',
                MOTD_SERVER='Create World',
                RCON_PASSWORD='rcon-super-secret',
                VELOCITY_FORWARDING_SECRET='fwd-super-secret',
            )
            subprocess.run(['bash', str(ROOT / 'shared/entrypoint.sh')], env=env, check=True, capture_output=True, text=True)

            config_yml = (data / 'config.yml').read_text(encoding='utf-8')
            self.assertIn('-Xms1G -Xmx2G', config_yml)
            self.assertIn('# keep=${RCON_PASSWORD}', config_yml)
            self.assertNotIn('rcon-super-secret', config_yml)

            props = server / 'server.properties'
            props_text = props.read_text(encoding='utf-8')
            self.assertIn('motd=Create World', props_text)
            self.assertIn('rcon.password=rcon-super-secret', props_text)
            self.assertIn('network-compression-threshold=-1', props_text)
            self.assertIn('# keep=${VELOCITY_FORWARDING_SECRET}', props_text)
            self.assertNotIn('fwd-super-secret', props_text)
            self.assertEqual(props.stat().st_mode & 0o777, 0o600)

            fp = server / 'config' / 'FabricProxy-Lite.toml'
            fp_text = fp.read_text(encoding='utf-8')
            self.assertIn('secret = "fwd-super-secret"', fp_text)
            self.assertIn('# keep=${RCON_PASSWORD}', fp_text)
            self.assertNotIn('rcon-super-secret', fp_text)
            self.assertEqual(fp.stat().st_mode & 0o777, 0o600)

            # Atomic failure check: partial envsubst failure leaves no target and no leftover temp file
            props.unlink()
            (bin_dir / 'envsubst').unlink()
            (bin_dir / 'envsubst').write_text('#!/usr/bin/env bash\necho "truncated"\nexit 1\n')
            (bin_dir / 'envsubst').chmod(0o755)
            failed = subprocess.run(['bash', str(ROOT / 'shared/entrypoint.sh')], env=env, capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(props.exists())
            self.assertEqual(list(server.glob('.server.properties.tmp.*')), [])


class BuildImagesWorkflowTests(unittest.TestCase):
    def _extract_wait_for_base_script(self) -> str:
        wf = (ROOT / '.github/workflows/build-images.yml').read_text(encoding='utf-8')
        m = re.search(r'script:\s*\|\n(.*?)\n\n  build:', wf, re.S)
        self.assertIsNotNone(m)
        return textwrap.dedent(m.group(1))

    def test_workflow_short_circuits_workflow_run_and_pins_head_sha(self):
        wf = (ROOT / '.github/workflows/build-images.yml').read_text(encoding='utf-8')
        self.assertIn(
            "if: github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success'",
            wf,
        )
        self.assertIn(
            "if: github.event_name != 'pull_request' && (github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success')",
            wf,
        )
        self.assertGreaterEqual(
            wf.count("ref: ${{ github.event_name == 'workflow_run' && github.event.workflow_run.head_sha || '' }}"),
            2,
        )
        self.assertIn(
            ":sha-${{ github.event_name == 'workflow_run' && github.event.workflow_run.head_sha || github.sha }}",
            wf,
        )

    def test_wait_for_base_script_blocks_failed_or_cancelled_push_and_short_circuits_workflow_run(self):
        node_bin = shutil.which('node')
        self.assertIsNotNone(node_bin, 'node binary is required to verify wait-for-base script')
        script = self._extract_wait_for_base_script()

        harness = f"""
const scenario = JSON.parse(process.argv[1]);
const failed = [];
const info = [];
let listCalls = 0;
const core = {{
  info: (m) => info.push(m),
  setFailed: (m) => failed.push(m),
}};
const context = scenario.context;
const github = {{
  rest: {{
    actions: {{
      listWorkflowRuns: async (params) => {{
        listCalls++;
        if (params.head_sha) {{
          return {{ data: {{ workflow_runs: scenario.shaRuns || [] }} }};
        }}
        if (params.status === 'in_progress') {{
          const next = (scenario.inProgressSeq && scenario.inProgressSeq.length)
            ? scenario.inProgressSeq.shift()
            : [];
          return {{ data: {{ total_count: next.length, workflow_runs: next }} }};
        }}
        if (params.status === 'queued') {{
          const next = (scenario.queuedSeq && scenario.queuedSeq.length)
            ? scenario.queuedSeq.shift()
            : [];
          return {{ data: {{ total_count: next.length, workflow_runs: next }} }};
        }}
        throw new Error('unexpected params: ' + JSON.stringify(params));
      }},
      getWorkflowRun: async ({{ run_id }}) => {{
        const run = (scenario.runsById || {{}})[String(run_id)];
        if (!run) throw new Error('missing run_id ' + run_id);
        return {{ data: run }};
      }},
    }},
  }},
}};
const realSetTimeout = global.setTimeout;
global.setTimeout = (fn, _ms) => realSetTimeout(fn, 1);

(async () => {{
{script}
}})().then(() => {{
  process.stdout.write(JSON.stringify({{ failed, info, listCalls }}));
}}).catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""

        def run_case(scenario: dict) -> dict:
            res = subprocess.run([node_bin, '-e', harness, json.dumps(scenario)], check=True, capture_output=True, text=True)
            return json.loads(res.stdout)

        base_ctx = {'eventName': 'push', 'sha': 'deadbeef', 'repo': {'owner': 'abwuge', 'repo': 'minecraft-server'}, 'payload': {}}

        # 1. push where base-image.yml for same SHA failed -> must fail
        out = run_case({
            'context': base_ctx,
            'shaRuns': [{'id': 10, 'run_number': 5, 'status': 'completed', 'conclusion': 'failure', 'head_sha': 'deadbeef'}],
        })
        self.assertEqual(len(out['failed']), 1)
        self.assertIn('failure', out['failed'][0])

        # 2. push where awaited in_progress base-image.yml was cancelled -> must fail
        out = run_case({
            'context': base_ctx,
            'inProgressSeq': [[{'id': 20, 'run_number': 6, 'head_sha': 'cafebabe'}], []],
            'queuedSeq': [[], []],
            'shaRuns': [],
            'runsById': {'20': {'id': 20, 'run_number': 6, 'status': 'completed', 'conclusion': 'cancelled', 'head_sha': 'cafebabe'}},
        })
        self.assertEqual(len(out['failed']), 1)
        self.assertIn('cancelled', out['failed'][0])

        # 3. push where awaited base-image.yml succeeded -> passes
        out = run_case({
            'context': base_ctx,
            'inProgressSeq': [[{'id': 30, 'run_number': 7, 'head_sha': 'deadbeef'}], []],
            'queuedSeq': [[], []],
            'shaRuns': [{'id': 30, 'run_number': 7, 'status': 'completed', 'conclusion': 'success', 'head_sha': 'deadbeef'}],
            'runsById': {'30': {'id': 30, 'run_number': 7, 'status': 'completed', 'conclusion': 'success', 'head_sha': 'deadbeef'}},
        })
        self.assertEqual(out['failed'], [])

        # 4. workflow_run with conclusion == 'success' -> short-circuits without calling listWorkflowRuns
        out = run_case({
            'context': {
                'eventName': 'workflow_run',
                'sha': 'floating',
                'repo': {'owner': 'abwuge', 'repo': 'minecraft-server'},
                'payload': {'workflow_run': {'conclusion': 'success', 'head_sha': 'pinnedsha'}},
            },
        })
        self.assertEqual(out['failed'], [])
        self.assertEqual(out['listCalls'], 0)


if __name__ == '__main__':
    unittest.main()
