from contextlib import redirect_stderr, redirect_stdout
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('manager', ROOT / 'mcnet.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ManagerTests(unittest.TestCase):
    def test_windows_and_iana_host_timezones_keep_offset_and_daylight_saving(self):
        mapping = Path(__file__).parents[1] / 'config/windows-timezones.json'
        self.assertEqual(m.timezone_name('China Standard Time', mapping), 'Asia/Shanghai')
        self.assertEqual(m.timezone_name('Asia/Tokyo', mapping), 'Asia/Tokyo')
        zone = ZoneInfo(m.timezone_name('Eastern Standard Time', mapping))
        self.assertEqual(datetime(2026, 1, 1, tzinfo=zone).utcoffset().total_seconds(), -5 * 3600)
        self.assertEqual(datetime(2026, 7, 1, tzinfo=zone).utcoffset().total_seconds(), -4 * 3600)

    def test_existing_native_games_wait_for_takeover_before_starting(self):
        states = [{'service': s, 'id': s, 'status': 0} for s in m.GAMES]
        containers = {s: {'State': {'Running': True}, 'Config': {
            'Labels': {'mcsmanager.instance.uuid': s}}} for s in m.GAMES}
        self.assertFalse(m.panel_ready(states, containers))
        for state in states: state['status'] = 3
        self.assertTrue(m.panel_ready(states, containers))
        for state in states: state['status'] = 0
        for info in containers.values(): info['Config']['Labels'] = {'com.docker.compose.project': 'mcnet'}
        self.assertTrue(m.panel_ready(states, containers))

    def test_matching_native_container_is_kept_and_legacy_container_is_migrated(self):
        config = {'docker': {'env': ['ONLINE_MODE=true'], 'networkMode': 'mcnet',
                            'extraVolumes': ['/srv/data/main|/data'], 'ports': []}}
        info = {'Image': 'sha256:current', 'Config': {'Env': ['ONLINE_MODE=true'],
                'Labels': {'mcsmanager.instance.uuid': 'stable'}},
                'Mounts': [{'Source': '/srv/data/main', 'Destination': '/data'}],
                'HostConfig': {'NetworkMode': 'mcnet', 'PortBindings': {}}}
        self.assertFalse(m.game_changed(info, config, 'sha256:current'))
        legacy = copy.deepcopy(info)
        legacy['Config']['Labels'] = {'com.docker.compose.project': 'mcnet'}
        self.assertTrue(m.game_changed(legacy, config, 'sha256:current'))
        self.assertTrue(m.game_changed(info, config, 'sha256:new'))
        changed = copy.deepcopy(config)
        changed['docker']['env'] = ['ONLINE_MODE=false']
        self.assertTrue(m.game_changed(info, changed, 'sha256:current'))

    def test_port_and_mount_changes_require_recreation(self):
        config = {'docker': {'env': [], 'networkMode': 'mcnet',
                            'extraVolumes': ['/srv/data/proxy|/data'],
                            'ports': ['25565:25565/tcp', '19132:19132/udp']}}
        info = {'Image': 'id', 'Config': {'Labels': {'mcsmanager.instance.uuid': 'id'}},
                'Mounts': [{'Source': '/srv/data/proxy', 'Destination': '/data'}],
                'HostConfig': {'NetworkMode': 'mcnet', 'PortBindings': {
                    '25565/tcp': [{'HostIp': '', 'HostPort': '25565'}],
                    '19132/udp': [{'HostIp': '', 'HostPort': '19132'}]}}}
        self.assertFalse(m.game_changed(info, config, 'id'))
        config['docker']['ports'][1] = '19135:19132/udp'
        self.assertTrue(m.game_changed(info, config, 'id'))

    def test_panel_ports_are_internal_and_caddy_owns_80_443(self):
        manager = object.__new__(m.Manager)
        manager.source = '/host_mnt/c/mcnet'
        manager.env = {'MCNET_DATA_PATH': manager.source + '/data',
                       'MCNET_NETWORK': 'mcnet', 'MCSM_PUBLIC_URL': 'https://mcsm.example.com', 'TZ': 'Asia/Tokyo'}
        for role in m.PANELS:
            spec = manager.panel_spec(role)
            self.assertNotIn('PortBindings', spec['HostConfig'])
        gateway = manager.gateway_spec()
        self.assertEqual(set(gateway['HostConfig']['PortBindings']), {'80/tcp', '443/tcp', '443/udp'})
        self.assertIn('MCSM_HOST=mcsm.example.com', gateway['Env'])
        daemon = manager.panel_spec('mcsm-daemon')
        self.assertTrue(any(bind['Target'] == manager.source + '/data'
                            for bind in daemon['HostConfig']['Mounts']))

    def test_docker_exec_output_is_demultiplexed(self):
        def frame(stream, text):
            data = text.encode()
            return bytes([stream, 0, 0, 0]) + struct.pack('>I', len(data)) + data
        self.assertEqual(m.demux(frame(1, 'ok') + frame(2, 'error')), b'okerror')
        with self.assertRaises(RuntimeError): m.demux(b'broken')

    def test_mcnet_sh_uses_custom_network_and_falls_back_to_mcnet(self):
        cases = [
            (
                '# MCNET_NETWORK=commented\n'
                '   # MCNET_NETWORK=indented-comment\n'
                '  MCNET_NETWORK = custom-net  \n'
                'MCSM_NODE_ADDRESS=127.0.0.1\n',
                'custom-net',
            ),
            (
                '# MCNET_NETWORK=commented\n'
                'MCNET_NETWORK=   \n'
                'MCSM_NODE_ADDRESS=127.0.0.1\n',
                'mcnet',
            ),
            (
                'MCSM_NODE_ADDRESS=127.0.0.1\n',
                'mcnet',
            ),
        ]
        for env_content, expected_net in cases:
            with self.subTest(expected_net=expected_net, env_content=env_content):
                with tempfile.TemporaryDirectory() as tmpdir:
                    work = Path(tmpdir)
                    shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                    (work / '.env').write_text(env_content, encoding='utf-8')
                    bin_dir = work / 'bin'
                    bin_dir.mkdir()
                    log_file = work / 'docker.log'
                    fake_docker = bin_dir / 'docker'
                    fake_docker.write_text(
                        '#!/usr/bin/env bash\n'
                        f'printf "%s\\n" "$*" >> "{log_file}"\n'
                        'if [ "$1" = "network" ] && [ "$2" = "inspect" ]; then exit 1; fi\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)
                    env = os.environ.copy()
                    env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                    proc = subprocess.run(
                        ['bash', str(work / 'mcnet.sh'), 'ps'],
                        cwd=work,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    calls = log_file.read_text(encoding='utf-8').splitlines()
                    self.assertIn(f'network inspect {expected_net}', calls)
                    self.assertIn(f'network create {expected_net}', calls)
                    run_calls = [c for c in calls if c.startswith('run ')]
                    self.assertEqual(len(run_calls), 1, msg=proc.stdout + proc.stderr)
                    self.assertIn(f'--network {expected_net} ', run_calls[0])

    def test_mcnet_ps1_network_offline_init_and_safe_regex_replace(self):
        ps1 = (ROOT / 'mcnet.ps1').read_text(encoding='utf-8')
        # Custom MCNET_NETWORK reading with fallback and no hardcoded mcnet in docker commands
        self.assertIn("$values['MCNET_NETWORK']", ps1)
        self.assertIn('& docker network inspect $network', ps1)
        self.assertIn('& docker network create $network', ps1)
        self.assertIn('--network $network', ps1)
        self.assertNotIn('& docker network inspect mcnet', ps1)
        self.assertNotIn('& docker network create mcnet', ps1)
        self.assertNotIn('--network mcnet', ps1)
        # Comment & whitespace handling when parsing .env in Manager
        self.assertIn("StartsWith('#')", ps1)
        self.assertIn('$Matches[1].Trim()', ps1)
        self.assertIn('$Matches[2].Trim()', ps1)
        # Offline fallback for UDP connect
        self.assertRegex(ps1, r"try\s*\{[^}]*\$udp\.Connect\('8\.8\.8\.8',80\)[^}]*\}\s*catch\s*\{[^}]*'127\.0\.0\.1'[^}]*\}\s*finally\s*\{[^}]*\$udp\.Dispose\(\)[^}]*\}")
        # Safe MatchEvaluator instead of raw string regex replacement
        self.assertIn('MatchEvaluator', ps1)
        self.assertNotIn('$replacement = "$Key=$Value"', ps1)

    def test_caddyfile_atomic_downloads_ci_workflow_and_gitignore(self):
        for sh_name in ('install.sh', 'mcnet.sh'):
            text = (ROOT / sh_name).read_text(encoding='utf-8')
            self.assertIn('[0-9a-fA-F]{40}', text)
            self.assertIn('mktemp -d', text)
            self.assertIn('config/gateway/Caddyfile', text)
            self.assertNotRegex(text, r'-o config/gateway/Caddyfile(?:\s|$)')
            self.assertIn('MCNET_SKIP_REFRESH=1', text)

        for ps_name in ('install.ps1', 'mcnet.ps1'):
            text = (ROOT / ps_name).read_text(encoding='utf-8')
            self.assertIn('^[0-9a-fA-F]{40}$', text)
            self.assertIn('[guid]::NewGuid()', text)
            self.assertIn("Join-Path $stage", text)
            self.assertIn('config/gateway/Caddyfile', text)
            self.assertNotIn("-OutFile 'config/gateway/Caddyfile'", text)
            self.assertIn('MCNET_SKIP_REFRESH', text)

        mcnet_ps1 = (ROOT / 'mcnet.ps1').read_text(encoding='utf-8')
        self.assertIn("& (Join-Path $PSScriptRoot 'mcnet.ps1') update @Arguments", mcnet_ps1)

        wf = (ROOT / '.github/workflows/build-images.yml').read_text(encoding='utf-8')
        self.assertNotIn('scripts/mcsm-container.cjs', wf)
        self.assertIn('pull_request:', wf)
        for required_path in ('mcnet.py', 'mcnet.sh', 'mcnet.ps1', 'install.sh', 'install.ps1'):
            self.assertIn(f"'{required_path}'", wf)
        # Verification runs once in standalone verify job, not repeated inside build matrix
        self.assertEqual(wf.count('python3 -B -m unittest discover -s tests'), 1)
        self.assertEqual(wf.count('bash -n install.sh mcnet.sh proxy/entrypoint.sh shared/entrypoint.sh'), 1)
        self.assertIn('  verify:', wf)
        self.assertIn('needs: [verify, wait-for-base]', wf)
        self.assertIn("if: github.event_name != 'pull_request'", wf)
        verify_idx = wf.index('  verify:')
        build_idx = wf.index('  build:')
        test_idx = wf.index('python3 -B -m unittest discover -s tests')
        pwsh_idx = wf.index("foreach ($file in @('install.ps1', 'mcnet.ps1'))")
        self.assertTrue(verify_idx < test_idx < build_idx)
        self.assertTrue(verify_idx < pwsh_idx < build_idx)

        base_wf = (ROOT / '.github/workflows/base-image.yml').read_text(encoding='utf-8')
        self.assertIn('  verify:', base_wf)
        self.assertIn('python3 -B -m unittest tests/test_resolver.py', base_wf)
        self.assertIn('needs: verify', base_wf)

        gitignore_lines = [
            line.strip()
            for line in (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        ]
        self.assertIn('__pycache__/', gitignore_lines)
        self.assertIn('*.py[cod]', gitignore_lines)

    def test_proxy_entrypoint_recovers_dangling_symlinks_preserves_user_files_and_writes_secret_0600(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data = root / 'data'
            opt = root / 'opt'
            bin_dir = root / 'bin'
            (data / 'plugins').mkdir(parents=True)
            (opt / 'plugins').mkdir(parents=True)
            (opt / 'templates').mkdir(parents=True)
            bin_dir.mkdir()

            baked_geyser = opt / 'plugins' / 'geyser.jar'
            baked_geyser.write_bytes(b'baked-geyser')
            baked_override = opt / 'plugins' / 'user-plugin.jar'
            baked_override.write_bytes(b'baked-override')
            (opt / 'templates' / 'velocity.toml.tmpl').write_text('online-mode = true\n')

            # Dangling symlink pointing to an old missing path
            dangling = data / 'plugins' / 'geyser.jar'
            dangling.symlink_to('/nonexistent/old/geyser.jar')
            # Real user file must be preserved untouched
            user_jar = data / 'plugins' / 'user-plugin.jar'
            user_jar.write_bytes(b'custom-user-jar')
            # Pre-existing secret with overly permissive mode 0644
            secret_file = data / 'forwarding.secret'
            secret_file.write_text('old-secret')
            secret_file.chmod(0o644)

            runtime_stub = root / 'runtime.py'
            runtime_stub.write_text('import sys\nassert sys.argv[1] == "prepare-proxy"\n')

            for tool, body in (
                ('envsubst', '#!/usr/bin/env bash\ncat\n'),
                ('java', '#!/usr/bin/env bash\nexit 0\n'),
            ):
                p = bin_dir / tool
                p.write_text(body)
                p.chmod(0o755)

            env = os.environ.copy()
            env.update(
                PATH=f"{bin_dir}:{env.get('PATH', '')}",
                MCNET_DATA_DIR=str(data),
                MCNET_OPT_PROXY_DIR=str(opt),
                MCNET_RUNTIME_PY=str(runtime_stub),
                VELOCITY_FORWARDING_SECRET='-n-tricky-secret',
            )
            subprocess.run(['bash', str(ROOT / 'proxy/entrypoint.sh')], env=env, check=True, capture_output=True, text=True)

            self.assertTrue(dangling.is_symlink())
            self.assertEqual(os.readlink(dangling), str(baked_geyser))
            self.assertFalse(user_jar.is_symlink())
            self.assertEqual(user_jar.read_bytes(), b'custom-user-jar')
            self.assertEqual(secret_file.read_text(), '-n-tricky-secret')
            self.assertEqual(secret_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(data.glob('.forwarding.secret.tmp.*')), [])

    def test_shared_entrypoint_recovers_dangling_symlinks_and_preserves_user_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            data = root / 'data'
            server = data / 'server'
            opt = root / 'opt'
            bin_dir = root / 'bin'
            (data / 'plugins').mkdir(parents=True)
            server.mkdir(parents=True)
            (opt / 'mcdr-plugins').mkdir(parents=True)
            (opt / 'templates').mkdir(parents=True)
            bin_dir.mkdir()

            baked_plugin = opt / 'mcdr-plugins' / 'prime_backup.mcdr'
            baked_plugin.write_bytes(b'baked-pb')
            baked_user_override = opt / 'mcdr-plugins' / 'user_override.mcdr'
            baked_user_override.write_bytes(b'baked-override')
            (opt / 'mcdr-config.yml.tmpl').write_text('handler: vanilla_handler\n')
            (opt / 'fabric-server-launch.jar').write_bytes(b'launcher')
            for d in ('.fabric', 'libraries', 'versions'):
                (opt / d).mkdir()

            # Pre-populate dangling symlinks for plugin and all four server runtime links
            (data / 'plugins' / 'prime_backup.mcdr').symlink_to('/missing/old/pb.mcdr')
            (server / 'fabric-server-launch.jar').symlink_to('/missing/old/launcher.jar')
            for d in ('.fabric', 'libraries', 'versions'):
                (server / d).symlink_to(f'/missing/old/{d}')
            # Real user plugin must be preserved
            user_plugin = data / 'plugins' / 'user_override.mcdr'
            user_plugin.write_bytes(b'custom-user-plugin')

            runtime_stub = root / 'runtime.py'
            runtime_stub.write_text('import sys\nassert sys.argv[1] == "prepare-server"\n')

            for tool, body in (
                ('envsubst', '#!/usr/bin/env bash\ncat\n'),
                ('mcdreforged', '#!/usr/bin/env bash\nexit 0\n'),
            ):
                p = bin_dir / tool
                p.write_text(body)
                p.chmod(0o755)

            env = os.environ.copy()
            env.update(
                PATH=f"{bin_dir}:{env.get('PATH', '')}",
                MCNET_DATA_DIR=str(data),
                MCNET_OPT_SERVER_DIR=str(opt),
                MCNET_RUNTIME_PY=str(runtime_stub),
                XMS='512M',
                XMX='1G',
            )
            subprocess.run(['bash', str(ROOT / 'shared/entrypoint.sh')], env=env, check=True, capture_output=True, text=True)

            self.assertEqual(os.readlink(data / 'plugins' / 'prime_backup.mcdr'), str(baked_plugin))
            self.assertFalse(user_plugin.is_symlink())
            self.assertEqual(user_plugin.read_bytes(), b'custom-user-plugin')
            self.assertEqual(os.readlink(server / 'fabric-server-launch.jar'), str(opt / 'fabric-server-launch.jar'))
            for d in ('.fabric', 'libraries', 'versions'):
                self.assertEqual(os.readlink(server / d), str(opt / d))

    def test_mcnet_sh_image_strips_whitespace_and_ignores_indented_comments(self):
        cases = [
            (
                '   # IMAGE_PROXY=evil/ignored:1\n'
                '  # GHCR_OWNER=ignored\n'
                '  GHCR_OWNER = myorg  \n'
                '  IMAGE_TAG = v2  \n'
                'MCSM_NODE_ADDRESS=127.0.0.1\n',
                'ghcr.io/myorg/mc-proxy:v2',
            ),
            (
                '   # IMAGE_PROXY=evil/ignored:1\n'
                '  IMAGE_PROXY = ghcr.io/custom/mc-proxy:sha-123  \n'
                'MCSM_NODE_ADDRESS=127.0.0.1\n',
                'ghcr.io/custom/mc-proxy:sha-123',
            ),
        ]
        for env_content, expected_image in cases:
            with self.subTest(expected_image=expected_image):
                with tempfile.TemporaryDirectory() as tmpdir:
                    work = Path(tmpdir)
                    shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                    (work / '.env').write_text(env_content, encoding='utf-8')
                    bin_dir = work / 'bin'
                    bin_dir.mkdir()
                    log_file = work / 'docker.log'
                    fake_docker = bin_dir / 'docker'
                    fake_docker.write_text(
                        '#!/usr/bin/env bash\n'
                        f'printf "%s\\n" "$*" >> "{log_file}"\n'
                        'exit 0\n',
                        encoding='utf-8',
                    )
                    fake_docker.chmod(0o755)
                    env = os.environ.copy()
                    env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                    subprocess.run(['bash', str(work / 'mcnet.sh'), 'ps'], cwd=work, env=env, check=True, capture_output=True, text=True)
                    run_calls = [c for c in log_file.read_text().splitlines() if c.startswith('run ')]
                    self.assertEqual(len(run_calls), 1)
                    self.assertIn(f'--entrypoint python3 {expected_image} /mcnet-host/mcnet.py ps', run_calls[0])

    def test_mcnet_sh_and_install_sh_sha_validation_atomic_stage_and_reexec(self):
        valid_sha = 'a' * 40
        with self.subTest('mcnet.sh rejects invalid SHA without touching files'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                (work / '.env.example').write_text('OLD_ENV\n')
                (work / 'mcnet.py').write_text('# old py\n')
                (work / 'config/gateway').mkdir(parents=True)
                (work / 'config/gateway/Caddyfile').write_text('old caddy\n')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text('#!/usr/bin/env bash\nprintf \'{"sha": "../bad-sha"}\'\n')
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(['bash', str(work / 'mcnet.sh'), 'update'], cwd=work, env=env, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual((work / '.env.example').read_text(), 'OLD_ENV\n')
                self.assertEqual((work / 'mcnet.py').read_text(), '# old py\n')
                self.assertEqual((work / 'config/gateway/Caddyfile').read_text(), 'old caddy\n')
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

        with self.subTest('mcnet.sh rolls back cleanly on mid-download failure'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                (work / '.env.example').write_text('OLD_ENV\n')
                (work / 'mcnet.py').write_text('# old py\n')
                (work / 'config/gateway').mkdir(parents=True)
                (work / 'config/gateway/Caddyfile').write_text('old caddy\n')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text(
                    '#!/usr/bin/env bash\n'
                    'url=""; out=""\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  case "$1" in\n'
                    '    -o) out="$2"; shift 2 ;;\n'
                    '    -*) shift ;;\n'
                    '    *) url="$1"; shift ;;\n'
                    '  esac\n'
                    'done\n'
                    f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                    'if [[ "$url" == *"/Caddyfile" ]]; then exit 22; fi\n'
                    'printf "NEW_CONTENT\\n" > "$out"\n'
                )
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(['bash', str(work / 'mcnet.sh'), 'update'], cwd=work, env=env, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                # None of the files should be partially overwritten
                self.assertEqual((work / '.env.example').read_text(), 'OLD_ENV\n')
                self.assertEqual((work / 'mcnet.py').read_text(), '# old py\n')
                self.assertEqual((work / 'config/gateway/Caddyfile').read_text(), 'old caddy\n')
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

        with self.subTest('mcnet.sh update re-execs updated script without looping'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                marker = work / 'new-manager.log'
                new_script = (
                    '#!/usr/bin/env bash\n'
                    'set -euo pipefail\n'
                    f'printf "SKIP=%s ARGS=%s\\n" "${{MCNET_SKIP_REFRESH:-0}}" "$*" > "{marker}"\n'
                )
                new_script_src = work / 'served-mcnet.sh'
                new_script_src.write_text(new_script)
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text(
                    '#!/usr/bin/env bash\n'
                    'url=""; out=""\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  case "$1" in\n'
                    '    -o) out="$2"; shift 2 ;;\n'
                    '    -*) shift ;;\n'
                    '    *) url="$1"; shift ;;\n'
                    '  esac\n'
                    'done\n'
                    f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                    f'if [[ "$url" == *"/mcnet.sh" ]]; then cp "{new_script_src}" "$out"; exit 0; fi\n'
                    'printf "OK\\n" > "$out"\n'
                )
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                subprocess.run(['bash', str(work / 'mcnet.sh'), 'update', 'proxy'], cwd=work, env=env, check=True, capture_output=True, text=True)
                self.assertEqual(marker.read_text().strip(), 'SKIP=1 ARGS=update proxy')
                self.assertTrue(os.access(work / 'mcnet.sh', os.X_OK))
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

        with self.subTest('install.sh validates SHA and stages atomically'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                target = work / 'install-target'
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                (bin_dir / 'docker').write_text('#!/usr/bin/env bash\nexit 0\n')
                (bin_dir / 'docker').chmod(0o755)
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text('#!/usr/bin/env bash\nprintf \'{"sha":"short"}\'\n')
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(['bash', str(ROOT / 'install.sh'), str(target)], env=env, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse((target / 'mcnet.sh').exists())
                self.assertEqual(list(target.glob('.mcnet-install.*')), [])

    def test_docker_url_encoding_and_up_tolerates_whitelist_sync_failure(self):
        recorded = []

        class RecordingDocker(m.Docker):
            def request(self, method, path, data=None, raw=False):
                recorded.append((method, path))
                if path.endswith('/json') and path.startswith('/containers/'):
                    return {'State': {'Running': True}}
                if path.endswith('/exec'):
                    return {'Id': 'exec/1?x=2'}
                if path.endswith('/start') and path.startswith('/exec/'):
                    return b''
                if path.endswith('/json') and path.startswith('/exec/'):
                    return {'ExitCode': 0}
                return {}

        docker = RecordingDocker()
        docker.stop('bad/name?1')
        docker.remove('bad/name#2')
        docker.execute('bad/name 3', ['echo', 'hi'])
        self.assertIn(('POST', '/containers/bad%2Fname%3F1/stop?t=60'), recorded)
        self.assertIn(('DELETE', '/containers/bad%2Fname%232'), recorded)
        self.assertIn(('POST', '/containers/bad%2Fname%203/exec'), recorded)
        self.assertIn(('POST', '/exec/exec%2F1%3Fx%3D2/start'), recorded)
        self.assertIn(('GET', '/exec/exec%2F1%3Fx%3D2/json'), recorded)

        # ensure_network and ensure_panel encode network and container names
        manager = object.__new__(m.Manager)
        manager.docker = docker
        manager.source = '/srv/mcnet'
        manager.env = {'MCNET_DATA_PATH': '/srv/mcnet/data', 'MCNET_NETWORK': 'my net/1', 'TZ': 'Etc/UTC'}
        recorded.clear()
        manager.ensure_network()
        self.assertIn(('GET', '/networks/my%20net%2F1'), recorded)

        # up() warns and completes when tail whitelist sync fails transiently
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / 'compose.yaml').write_text('legacy\n')
            (tmp_root / 'config/gateway').mkdir(parents=True)
            (tmp_root / 'config/gateway/Caddyfile').write_text(':80 {}\n')

            class FakeUpDocker:
                def inspect(self, name):
                    return {'State': {'Running': True, 'Status': 'running'},
                            'Image': 'img-id',
                            'Config': {'Env': [], 'Labels': {'mcsmanager.instance.uuid': 'u1'}},
                            'Mounts': [], 'HostConfig': {'NetworkMode': 'mcnet', 'PortBindings': {}}}
                def image_id(self, img): return 'img-id'
                def pull(self, img): pass
                def request(self, method, path, data=None, raw=False): return {}
                def execute(self, name, cmd): return 'ready'

            up_mgr = object.__new__(m.Manager)
            up_mgr.docker = FakeUpDocker()
            up_mgr.source = str(tmp_root)
            up_mgr.env = {'MCNET_DATA_PATH': str(tmp_root / 'data'), 'MCNET_NETWORK': 'mcnet', 'TZ': 'Etc/UTC'}
            up_mgr.ensure_network = lambda: None
            up_mgr.ensure_panel = lambda svc: None
            up_mgr.wait = lambda cond, desc, timeout=180: None
            up_mgr.control = lambda cmd, services=(): json.dumps({s: {'docker': {'env': [], 'networkMode': 'mcnet', 'extraVolumes': [], 'ports': []}} for s in m.GAMES}) if cmd == 'config' else '[]'
            up_mgr.start_game = lambda svc: None
            up_mgr.stop_game = lambda svc: None
            status_called = []
            up_mgr.status = lambda: status_called.append(True)
            def failing_runtime(args):
                raise subprocess.CalledProcessError(1, ['python3', '/opt/mcnet/runtime.py', *args])
            up_mgr.runtime = failing_runtime

            stderr_buf = io.StringIO()
            with patch.object(m, 'ROOT', tmp_root), patch('sys.stderr', stderr_buf):
                up_mgr.up(m.GAMES)
            self.assertFalse((tmp_root / 'compose.yaml').exists())
            self.assertEqual(status_called, [True])
            self.assertIn('[warn]', stderr_buf.getvalue())

            # Explicit whitelist sync via run() must still fail
            with self.assertRaises(subprocess.CalledProcessError):
                up_mgr.run('whitelist', ['sync'])

    def test_whitelist_toggle_skips_panel_sync_when_daemon_stopped_and_syncs_when_running(self):
        for state_name, daemon_info in (
            ('missing', None),
            ('stopped', {'State': {'Running': False, 'Status': 'exited'}}),
        ):
            for action in ('on', 'off'):
                with self.subTest(daemon_state=state_name, action=action):
                    class StoppedDaemonDocker:
                        def inspect(self, name):
                            self.inspected = name
                            return daemon_info

                    mgr = object.__new__(m.Manager)
                    mgr.docker = StoppedDaemonDocker()
                    runtime_calls = []
                    control_calls = []
                    mgr.runtime = lambda args: runtime_calls.append(args)
                    mgr.control = lambda cmd, services=(): control_calls.append((cmd, services))

                    stdout_buf = io.StringIO()
                    with patch('sys.stdout', stdout_buf):
                        mgr.run('whitelist', [action])

                    self.assertEqual(runtime_calls, [['whitelist', action]])
                    self.assertEqual(mgr.docker.inspected, 'mcnet-mcsm-daemon')
                    self.assertEqual(control_calls, [])
                    self.assertIn('已跳过面板同步', stdout_buf.getvalue())

        for action in ('on', 'off'):
            with self.subTest(daemon_state='running_ok', action=action):
                class RunningDaemonDocker:
                    def inspect(self, name):
                        return {'State': {'Running': True, 'Status': 'running'}}

                mgr = object.__new__(m.Manager)
                mgr.docker = RunningDaemonDocker()
                runtime_calls = []
                control_calls = []
                mgr.runtime = lambda args: runtime_calls.append(args)
                mgr.control = lambda cmd, services=(): control_calls.append((cmd, services))

                mgr.run('whitelist', [action])

                self.assertEqual(runtime_calls, [['whitelist', action]])
                self.assertEqual(control_calls, [('sync', ())])

        with self.subTest(daemon_state='running_sync_error'):
            class RunningDaemonDocker:
                def inspect(self, name):
                    return {'State': {'Running': True, 'Status': 'running'}}

            mgr = object.__new__(m.Manager)
            mgr.docker = RunningDaemonDocker()
            mgr.runtime = lambda args: None
            def failing_control(cmd, services=()):
                raise m.DockerError(500, 'daemon exec failed')
            mgr.control = failing_control

            with self.assertRaisesRegex(m.DockerError, 'daemon exec failed'):
                mgr.run('whitelist', ['on'])

    def test_mcnet_ps1_ps51_network_check_create_error_and_clean_data(self):
        ps1 = (ROOT / 'mcnet.ps1').read_text(encoding='utf-8')
        # PS 5.1 safe network inspect: temporarily relax ErrorActionPreference inside try/finally
        self.assertRegex(
            ps1,
            r"try\s*\{[^}]*\$ErrorActionPreference\s*=\s*'Continue'[^}]*& docker network inspect \$network 2>\$null \| Out-Null[^}]*\$LASTEXITCODE -ne 0[^}]*\}\s*finally\s*\{[^}]*\$ErrorActionPreference\s*=\s*\$prevErrorAction[^}]*\}",
        )
        # Network create checks $LASTEXITCODE and throws
        self.assertRegex(
            ps1,
            r"& docker network create \$network \| Out-Null\s*if \(\$LASTEXITCODE -ne 0\)\s*\{\s*throw\s+",
        )
        # clean-data exits 1 when cancelled, skips Manager down when .env missing, and checks Test-Path before Remove-Item
        self.assertRegex(
            ps1,
            r"'clean-data'\s*\{[^}]*Read-Host[^}]*-ne 'YES'\)\s*\{\s*exit 1\s*\}\s*if \(Test-Path '\.env'\)\s*\{\s*Manager down\s*\}\s*if \(Test-Path 'data'\)\s*\{\s*Remove-Item -Recurse -Force 'data'\s*\}",
        )

    def test_mcnet_sh_refresh_cleans_stage_on_first_download_mv_failure_and_signal(self):
        import signal
        import time

        valid_sha = 'b' * 40

        with self.subTest('first file download failure cleans stage immediately'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                (work / '.env.example').write_text('OLD_ENV\n')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text(
                    '#!/usr/bin/env bash\n'
                    'url=""; out=""\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  case "$1" in\n'
                    '    -o) out="$2"; shift 2 ;;\n'
                    '    -*) shift ;;\n'
                    '    *) url="$1"; shift ;;\n'
                    '  esac\n'
                    'done\n'
                    f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                    'if [[ "$url" == *"/.env.example" ]]; then exit 22; fi\n'
                    'printf "OK\\n" > "$out"\n'
                )
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(['bash', str(work / 'mcnet.sh'), 'update'], cwd=work, env=env, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual((work / '.env.example').read_text(), 'OLD_ENV\n')
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

        with self.subTest('mv failure cleans stage without leaving temp dir'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text(
                    '#!/usr/bin/env bash\n'
                    'url=""; out=""\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  case "$1" in\n'
                    '    -o) out="$2"; shift 2 ;;\n'
                    '    -*) shift ;;\n'
                    '    *) url="$1"; shift ;;\n'
                    '  esac\n'
                    'done\n'
                    f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                    'printf "OK\\n" > "$out"\n'
                )
                fake_curl.chmod(0o755)
                fake_mv = bin_dir / 'mv'
                fake_mv.write_text('#!/usr/bin/env bash\nexit 1\n')
                fake_mv.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(['bash', str(work / 'mcnet.sh'), 'update'], cwd=work, env=env, capture_output=True, text=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

        with self.subTest('SIGTERM during refresh cleans stage dir'):
            with tempfile.TemporaryDirectory() as tmpdir:
                work = Path(tmpdir)
                shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
                bin_dir = work / 'bin'
                bin_dir.mkdir()
                ready_file = work / 'download-started'
                fake_curl = bin_dir / 'curl'
                fake_curl.write_text(
                    '#!/usr/bin/env bash\n'
                    'url=""; out=""\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  case "$1" in\n'
                    '    -o) out="$2"; shift 2 ;;\n'
                    '    -*) shift ;;\n'
                    '    *) url="$1"; shift ;;\n'
                    '  esac\n'
                    'done\n'
                    f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                    f'touch "{ready_file}"\n'
                    'sleep 30\n'
                )
                fake_curl.chmod(0o755)
                env = os.environ.copy()
                env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"
                with subprocess.Popen(
                    ['bash', str(work / 'mcnet.sh'), 'update'],
                    cwd=work,
                    env=env,
                    start_new_session=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as proc:
                    try:
                        deadline = time.monotonic() + 10
                        while not ready_file.exists() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertTrue(ready_file.exists(), 'fake curl did not start downloading')
                        self.assertEqual(len(list(work.glob('.mcnet-refresh.*'))), 1)
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.wait(timeout=10)
                    finally:
                        if proc.poll() is None:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait(timeout=5)
                    self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(list(work.glob('.mcnet-refresh.*')), [])

    def test_down_respects_specific_services_and_validates_unknown(self):
        stopped = []

        class RecordingDocker:
            def stop(self, name):
                stopped.append(name)

        manager = object.__new__(m.Manager)
        manager.docker = RecordingDocker()
        manager.env = {}

        manager.run('down', ['proxy'])
        self.assertEqual(stopped, ['mcnet-proxy'])

        stopped.clear()
        manager.run('down', ['mcsm-daemon', 'main', 'main'])
        self.assertEqual(stopped, ['mcnet-main', 'mcnet-mcsm-daemon'])

        stopped.clear()
        manager.run('down', [])
        self.assertEqual(
            stopped,
            ['mcnet-proxy', 'mcnet-create', 'mcnet-mirror', 'mcnet-main',
             'mcnet-gateway', 'mcnet-mcsm-web', 'mcnet-mcsm-daemon'],
        )

        with self.assertRaises(ValueError):
            manager.run('down', ['nonexistent'])

    def test_restart_requires_alive_daemon_before_removing_game_containers(self):
        events = []

        class FakeDocker:
            def __init__(self, daemon_state):
                self.daemon_state = daemon_state

            def inspect(self, name):
                if name == 'mcnet-mcsm-daemon':
                    return self.daemon_state
                return {'State': {'Running': True, 'Status': 'running'}}

            def stop(self, name):
                events.append(('stop', name))

            def remove(self, name):
                events.append(('remove', name))

            def request(self, method, path, data=None, raw=False):
                events.append((method, path))
                return {}

        # Daemon stopped: restart main must fail before stopping/removing mcnet-main
        manager = object.__new__(m.Manager)
        manager.docker = FakeDocker({'State': {'Running': False}})
        manager.env = {}
        manager.status = lambda: events.append(('status',))
        with self.assertRaises(RuntimeError):
            manager.run('restart', ['main'])
        self.assertEqual(events, [])

        # Daemon missing: restart gateway (non-game) is still allowed
        manager.docker = FakeDocker(None)
        manager.run('restart', ['gateway'])
        self.assertIn(('POST', '/containers/mcnet-gateway/restart?t=30'), events)

        # Daemon running but control status fails: must fail before deleting container
        events.clear()
        manager.docker = FakeDocker({'State': {'Running': True}})
        manager.control = lambda cmd, services=(): (_ for _ in ()).throw(RuntimeError('daemon auth failed'))
        with self.assertRaises(RuntimeError):
            manager.run('restart', ['main'])
        self.assertEqual(events, [])

        # Daemon running and healthy: restart deduplicates and restarts game container
        events.clear()
        manager.control = lambda cmd, services=(): json.dumps([{'service': s, 'status': 0} for s in services])
        manager.wait = lambda cond, desc, timeout=180: None
        manager.start_game = lambda svc: events.append(('start', svc))
        manager.run('restart', ['main', 'main'])
        self.assertEqual(events, [('stop', 'mcnet-main'), ('remove', 'mcnet-main'), ('start', 'main'), ('status',)])

    def test_gateway_spec_strictly_validates_mcsm_public_url_scheme(self):
        manager = object.__new__(m.Manager)
        manager.source = '/srv/mcnet'

        for url, expected in (
            ('', 'localhost'),
            ('   ', 'localhost'),
            ('https://mcsm.example.com', 'mcsm.example.com'),
            ('http://panel.local:8080/path', 'panel.local'),
        ):
            manager.env = {
                'MCNET_DATA_PATH': '/srv/mcnet/data',
                'MCNET_NETWORK': 'mcnet',
                'MCSM_PUBLIC_URL': url,
                'TZ': 'Etc/UTC',
            }
            spec = manager.gateway_spec()
            self.assertIn('MCSM_HOST=' + expected, spec['Env'])

        for bad_url in ('mcsm.example.com', 'ftp://mcsm.example.com', 'ws://mcsm.example.com', 'https://', 'https:///only-path'):
            with self.subTest(bad_url=bad_url):
                manager.env = {
                    'MCNET_DATA_PATH': '/srv/mcnet/data',
                    'MCNET_NETWORK': 'mcnet',
                    'MCSM_PUBLIC_URL': bad_url,
                    'TZ': 'Etc/UTC',
                }
                with self.assertRaises(ValueError):
                    manager.gateway_spec()

    def test_docker_pull_streams_line_by_line_and_propagates_errors(self):
        class FakeResponse:
            def __init__(self, status, lines, body=b''):
                self.status = status
                self._lines = list(lines)
                self._body = body
                self.read_called = False
                self.lines_read = 0

            def readline(self):
                if not self._lines:
                    return b''
                self.lines_read += 1
                return self._lines.pop(0)

            def read(self):
                self.read_called = True
                return self._body

        class FakeConnection:
            def __init__(self, response, timeout):
                self.response = response
                self.timeout = timeout
                self.closed = False
                self.requests = []

            def request(self, method, path, body=None, headers=None):
                self.requests.append((method, path))

            def getresponse(self):
                return self.response

            def close(self):
                self.closed = True

        # Streaming success reads line-by-line without calling read()
        resp = FakeResponse(200, [b'{"status":"Pulling"}\r\n', b'\r\n', b'{"status":"Done"}\r\n'])
        conns = []
        docker = m.Docker()
        docker._connect = lambda timeout=240: conns.append(FakeConnection(resp, timeout)) or conns[-1]
        docker.pull('ghcr.io/abwuge/mc-proxy:latest', timeout=90)
        self.assertFalse(resp.read_called)
        self.assertEqual(resp.lines_read, 3)
        self.assertEqual(conns[-1].timeout, 90)
        self.assertTrue(conns[-1].closed)

        # Mid-stream error aborts immediately without reading remaining lines
        err_resp = FakeResponse(200, [
            b'{"status":"Pulling"}\r\n',
            b'{"error":"pull access denied"}\r\n',
            b'{"status":"never reached"}\r\n',
        ])
        docker._connect = lambda timeout=240: conns.append(FakeConnection(err_resp, timeout)) or conns[-1]
        with self.assertRaisesRegex(RuntimeError, 'pull access denied'):
            docker.pull('ghcr.io/abwuge/mc-proxy:latest')
        self.assertEqual(err_resp.lines_read, 2)
        self.assertTrue(conns[-1].closed)

        # HTTP error status raises DockerError
        http_err_resp = FakeResponse(404, [], body=b'{"message":"manifest unknown"}')
        docker._connect = lambda timeout=240: conns.append(FakeConnection(http_err_resp, timeout)) or conns[-1]
        with self.assertRaises(m.DockerError) as ctx:
            docker.pull('ghcr.io/abwuge/mc-proxy:missing')
        self.assertEqual(ctx.exception.status, 404)
        self.assertTrue(conns[-1].closed)

    def test_panel_spec_daemon_env_is_minimal_and_web_daemon_data_is_readonly(self):
        manager = object.__new__(m.Manager)
        manager.source = '/srv/mcnet'
        manager.env = {
            'MCNET_DATA_PATH': '/srv/mcnet/data',
            'MCNET_NETWORK': 'mcnet',
            'TZ': 'Asia/Shanghai',
            'RCON_PASSWORD': 'super-secret-rcon',
            'VELOCITY_FORWARDING_SECRET': 'super-secret-forward',
            'MCSM_ADMIN_PASSWORD': 'SecretAdminPassword1',
            'MAIN_XMX': '6G',
            'MOTD_PROXY': 'hello',
            'ONLINE_MODE': 'true',
        }
        daemon_spec = manager.panel_spec('mcsm-daemon')
        self.assertEqual(
            daemon_spec['Env'],
            ['MCNET_DATA_PATH=/srv/mcnet/data', 'MCNET_NETWORK=mcnet', 'TZ=Asia/Shanghai'],
        )
        # Changing unrelated game parameters or secrets must not alter daemon spec
        manager.env['MAIN_XMX'] = '8G'
        manager.env['RCON_PASSWORD'] = 'rotated-secret'
        self.assertEqual(manager.panel_spec('mcsm-daemon'), daemon_spec)

        # mcsm-web mounts /mcnet-daemon-data explicitly as ReadOnly: True
        web_spec = manager.panel_spec('mcsm-web')
        daemon_data_mount = next(
            bind for bind in web_spec['HostConfig']['Mounts']
            if bind['Target'] == '/mcnet-daemon-data'
        )
        self.assertTrue(daemon_data_mount['ReadOnly'])

    def test_read_env_strips_values_consistently(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            (tmp_root / '.env').write_text(
                '  # comment=ignored\n'
                '  GHCR_OWNER =  myorg  \n'
                '  MOTD_PROXY =  hello world  \n'
                'EMPTY_KEY =   \n',
                encoding='utf-8',
            )
            with patch.object(m, 'ROOT', tmp_root):
                parsed = m.read_env()
            self.assertEqual(
                parsed,
                {'GHCR_OWNER': 'myorg', 'MOTD_PROXY': 'hello world', 'EMPTY_KEY': ''},
            )

    def test_install_and_update_preserve_existing_caddyfile_and_save_example(self):
        valid_sha = 'c' * 40
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            bin_dir = work / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'docker').write_text('#!/usr/bin/env bash\nexit 0\n')
            (bin_dir / 'docker').chmod(0o755)
            stub_mcnet = work / 'stub-mcnet.sh'
            stub_mcnet.write_text('#!/usr/bin/env bash\nexit 0\n')
            fake_curl = bin_dir / 'curl'
            fake_curl.write_text(
                '#!/usr/bin/env bash\n'
                'url=""; out=""\n'
                'while [ $# -gt 0 ]; do\n'
                '  case "$1" in\n'
                '    -o) out="$2"; shift 2 ;;\n'
                '    -*) shift ;;\n'
                '    *) url="$1"; shift ;;\n'
                '  esac\n'
                'done\n'
                f'if [[ "$url" == *"/commits/main" ]]; then printf \'{{"sha":"{valid_sha}"}}\'; exit 0; fi\n'
                f'if [[ "$url" == *"/mcnet.sh" ]]; then cp "{stub_mcnet}" "$out"; exit 0; fi\n'
                'if [[ "$url" == *"/Caddyfile" ]]; then printf "UPSTREAM_CADDY\\n" > "$out"; exit 0; fi\n'
                'printf "OK\\n" > "$out"\n'
            )
            fake_curl.chmod(0o755)
            env = os.environ.copy()
            env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"

            # 1. install.sh writes Caddyfile when absent, preserves it and saves .example when present
            target = work / 'install-dir'
            subprocess.run(['bash', str(ROOT / 'install.sh'), str(target)], env=env, check=True, capture_output=True, text=True)
            self.assertEqual((target / 'config/gateway/Caddyfile').read_text(), 'UPSTREAM_CADDY\n')
            self.assertFalse((target / 'config/gateway/Caddyfile.example').exists())

            (target / 'config/gateway/Caddyfile').write_text('USER_CUSTOM_CADDY\n')
            subprocess.run(['bash', str(ROOT / 'install.sh'), str(target)], env=env, check=True, capture_output=True, text=True)
            self.assertEqual((target / 'config/gateway/Caddyfile').read_text(), 'USER_CUSTOM_CADDY\n')
            self.assertEqual((target / 'config/gateway/Caddyfile.example').read_text(), 'UPSTREAM_CADDY\n')

            # 2. mcnet.sh update preserves existing Caddyfile and writes .example
            upd = work / 'update-dir'
            upd.mkdir()
            shutil.copy2(ROOT / 'mcnet.sh', upd / 'mcnet.sh')
            (upd / 'config/gateway').mkdir(parents=True)
            (upd / 'config/gateway/Caddyfile').write_text('USER_UPDATE_CADDY\n')
            subprocess.run(['bash', str(upd / 'mcnet.sh'), 'update'], cwd=upd, env=env, check=True, capture_output=True, text=True)
            self.assertEqual((upd / 'config/gateway/Caddyfile').read_text(), 'USER_UPDATE_CADDY\n')
            self.assertEqual((upd / 'config/gateway/Caddyfile.example').read_text(), 'UPSTREAM_CADDY\n')

        # 3. install.ps1 and mcnet.ps1 guard Caddyfile overwrite with Test-Path and save .example
        for ps_name in ('install.ps1', 'mcnet.ps1'):
            text = (ROOT / ps_name).read_text(encoding='utf-8')
            self.assertIn("config/gateway/Caddyfile.example", text)
            self.assertRegex(text, r"-eq 'config/gateway/Caddyfile' -and \(Test-Path ")

    def test_mcnet_sh_init_atomic_0600_preserves_inode_and_clean_data_without_env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
            shutil.copy2(ROOT / '.env.example', work / '.env.example')

            # First init creates .env with 0600 atomically (no leftover temp files)
            subprocess.run(['bash', str(work / 'mcnet.sh'), 'init'], cwd=work, check=True, capture_output=True, text=True)
            env_file = work / '.env'
            self.assertTrue(env_file.exists())
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(work.glob('.env.*.tmp')), [])
            original_inode = env_file.stat().st_ino

            # Subsequent init tightens permissions back to 0600 while preserving inode
            env_file.chmod(0o644)
            subprocess.run(['bash', str(work / 'mcnet.sh'), 'init'], cwd=work, check=True, capture_output=True, text=True)
            self.assertEqual(env_file.stat().st_ino, original_inode)
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)

            # clean-data in uninitialized dir (no .env) deletes data/ without creating .env
            uninit = work / 'uninit'
            uninit.mkdir()
            shutil.copy2(ROOT / 'mcnet.sh', uninit / 'mcnet.sh')
            shutil.copy2(ROOT / '.env.example', uninit / '.env.example')
            (uninit / 'data').mkdir()
            (uninit / 'data/file.txt').write_text('x')
            subprocess.run(
                ['bash', str(uninit / 'mcnet.sh'), 'clean-data'],
                cwd=uninit,
                input='YES\n',
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertFalse((uninit / 'data').exists())
            self.assertFalse((uninit / '.env').exists())

    def test_mcnet_ps1_logs_console_exitcode_and_init_safe_write_acl(self):
        ps1 = (ROOT / 'mcnet.ps1').read_text(encoding='utf-8')
        # logs validates services, supports --no-follow/passthrough, defaults to -f --tail=200, and propagates $LASTEXITCODE
        self.assertRegex(
            ps1,
            r"(?s)'logs'\s*\{.*?\$validServices\s*=\s*@\('proxy',\s*'main',\s*'mirror',\s*'create',\s*'mcsm-web',\s*'mcsm-daemon',\s*'gateway'\).*?'--no-follow'.*?'--tail=200'.*?& docker @dockerArgs\s*if \(\$LASTEXITCODE -ne 0\)\s*\{\s*exit \$LASTEXITCODE\s*\}",
        )
        self.assertRegex(
            ps1,
            r"(?s)'console'\s*\{.*?& docker attach \"mcnet-\$\(\$Arguments\[0\]\)\"\s*if \(\$LASTEXITCODE -ne 0\)\s*\{\s*exit \$LASTEXITCODE\s*\}",
        )
        # Init protects private file ACL and uses atomic temp file move
        self.assertIn('function Protect-PrivateFile', ps1)
        self.assertIn('SetAccessRuleProtection($true, $false)', ps1)
        self.assertIn('Protect-PrivateFile $tmpPath', ps1)
        self.assertIn('Move-Item -Force $tmpPath $envPath', ps1)
        self.assertIn('Protect-PrivateFile $envPath', ps1)


def _pack_rcon(identity, kind, body):
    if isinstance(body, str):
        body = body.encode('utf-8')
    payload = struct.pack('<ii', identity, kind) + body + b'\0\0'
    return struct.pack('<i', len(payload)) + payload


def _read_rcon_packet(conn):
    def exact(n):
        buf = b''
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf
    hdr = exact(4)
    if hdr is None:
        return None
    size = struct.unpack('<i', hdr)[0]
    body = exact(size)
    identity, kind = struct.unpack('<ii', body[:8])
    return identity, kind, body[8:-2].decode('utf-8', errors='replace')


class _MockRconServer:
    def __init__(self, password, handler, *, send_pre_auth_empty=False):
        self.password = password
        self.handler = handler
        self.send_pre_auth_empty = send_pre_auth_empty
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        self._stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.5)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                pkt = _read_rcon_packet(conn)
                if not pkt:
                    continue
                req_id, kind, secret = pkt
                if kind == 3:
                    if self.send_pre_auth_empty:
                        conn.sendall(_pack_rcon(req_id, 0, ''))
                    if secret != self.password:
                        conn.sendall(_pack_rcon(-1, 2, ''))
                        continue
                    conn.sendall(_pack_rcon(req_id, 2, ''))
                cmd_pkt = _read_rcon_packet(conn)
                if not cmd_pkt:
                    continue
                cmd_id, _, cmd_text = cmd_pkt
                chunks = self.handler(cmd_text)
                if isinstance(chunks, str):
                    chunks = [chunks]
                for chunk in chunks:
                    conn.sendall(_pack_rcon(cmd_id, 0, chunk))

    def close(self):
        self._stop = True
        self.sock.close()
        self.thread.join(timeout=2)


class _FakeDocker:
    def __init__(self, containers=None, networks=None, exec_map=None):
        self.containers = containers or {}
        self.networks = set(networks if networks is not None else ['mcnet'])
        self.exec_map = exec_map or {}

    def inspect(self, name):
        return self.containers.get(name)

    def request(self, method, path, data=None, raw=False, timeout=240):
        if method == 'GET' and path.startswith('/networks/'):
            net = path[len('/networks/'):]
            if net in self.networks:
                return {'Name': net}
            raise m.DockerError(404, f'network {net} not found')
        raise AssertionError(f'Unexpected Docker request: {method} {path}')

    def execute(self, name, command):
        key = (name, tuple(command))
        if key in self.exec_map:
            value = self.exec_map[key]
            if isinstance(value, Exception):
                raise value
            return value
        raise m.DockerError(404, f'exec not mocked: {name} {command}')


def _make_manager(docker, env=None, *, env_exists=True, data_path_mismatch=None, tz_error=None):
    mgr = object.__new__(m.Manager)
    mgr.docker = docker
    mgr.env_exists = env_exists
    mgr.env = dict(env or {})
    mgr.env.setdefault('MCNET_NETWORK', 'mcnet')
    mgr.source = '/srv/mcnet'
    mgr.data_path_mismatch = data_path_mismatch
    mgr.tz_error = tz_error
    return mgr


class CliOpsUpgradeTests(unittest.TestCase):
    def test_ps_maps_panel_status_codes_health_resources_ports_and_json(self):
        self.assertEqual(m.panel_status_label(-1), '忙碌')
        self.assertEqual(m.panel_status_label(0), '已停止')
        self.assertEqual(m.panel_status_label(1), '停止中')
        self.assertEqual(m.panel_status_label(2), '启动中')
        self.assertEqual(m.panel_status_label(3), '运行中')
        self.assertEqual(m.panel_status_label(99), '99')
        self.assertEqual(m.panel_status_label(None), '未知')

        self.assertEqual(m.format_bytes(512), '512 B')
        self.assertEqual(m.format_bytes(2048), '2.0 KiB')
        self.assertEqual(m.format_bytes(256 * 1024 ** 2), '256.0 MiB')
        self.assertEqual(m.format_bytes(int(1.5 * 1024 ** 3)), '1.50 GiB')
        self.assertIsNone(m.format_bytes(None))
        self.assertIsNone(m.format_bytes(True))

        containers = {
            'mcnet-main': {
                'State': {'Status': 'running', 'Running': True, 'Health': {'Status': 'healthy'}},
                'HostConfig': {'PortBindings': {}},
                'NetworkSettings': {'Ports': {}},
            },
            'mcnet-mirror': {
                'State': {'Status': 'running', 'Running': True, 'Health': {'Status': 'starting'}},
                'HostConfig': {'PortBindings': {}},
                'NetworkSettings': {'Ports': {}},
            },
            'mcnet-create': {
                'State': {'Status': 'exited', 'Running': False, 'Health': {'Status': 'unhealthy'}},
                'HostConfig': {'PortBindings': {}},
                'NetworkSettings': {'Ports': {}},
            },
            'mcnet-proxy': {
                'State': {'Status': 'running', 'Running': True, 'Health': {'Status': 'healthy'}},
                'NetworkSettings': {
                    'Ports': {
                        '25565/tcp': [
                            {'HostIp': '0.0.0.0', 'HostPort': '25565'},
                            {'HostIp': '::', 'HostPort': '25565'},
                        ],
                        '19132/udp': [{'HostIp': '0.0.0.0', 'HostPort': '19132'}],
                    }
                },
            },
            'mcnet-mcsm-daemon': {'State': {'Status': 'running', 'Running': True}},
            'mcnet-mcsm-web': {'State': {'Status': 'running', 'Running': True}},
            'mcnet-gateway': {
                'State': {'Status': 'running', 'Running': True},
                'HostConfig': {
                    'PortBindings': {
                        '443/udp': [{'HostIp': '', 'HostPort': '443'}],
                        '80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '8080'}],
                        '443/tcp': [{'HostIp': '', 'HostPort': '443'}],
                    }
                },
            },
        }
        panel_states = [
            {'service': 'main', 'id': 'id-main', 'status': 3, 'processType': 'docker', 'cpu': 12.5, 'memory': int(1.5 * 1024 ** 3)},
            {'service': 'mirror', 'id': 'id-mirror', 'status': 2, 'processType': 'docker', 'cpu': 3.0, 'memory': 512 * 1024 ** 2},
            {'service': 'create', 'id': 'id-create', 'status': 0, 'processType': 'docker', 'cpu': 0, 'memory': 0},
            {'service': 'proxy', 'id': 'id-proxy', 'status': 42, 'processType': 'docker', 'cpu': 1.2, 'memory': 256 * 1024 ** 2},
        ]
        docker = _FakeDocker(
            containers=containers,
            exec_map={('mcnet-mcsm-daemon', ('node', '/opt/mcnet/control.cjs', 'status')): json.dumps(panel_states)},
        )
        mgr = _make_manager(docker)

        # Human-readable ps output
        out = io.StringIO()
        with redirect_stdout(out):
            mgr.run('ps', [])
        text = out.getvalue()
        self.assertIn('main: running (healthy)；面板状态 运行中；docker；CPU 12.5% / 内存 1.50 GiB', text)
        self.assertIn('mirror: running (starting)；面板状态 启动中；docker；CPU 3.0% / 内存 512.0 MiB', text)
        self.assertIn('create: exited (unhealthy)；面板状态 已停止；docker', text)
        self.assertNotIn('create: exited (unhealthy)；面板状态 已停止；docker；CPU', text)
        self.assertIn('proxy: running (healthy)；面板状态 42；docker；CPU 1.2% / 内存 256.0 MiB；端口 19132->19132/udp, 25565->25565/tcp', text)
        self.assertIn('gateway: running；端口 127.0.0.1:8080->80/tcp, 443->443/tcp, 443->443/udp', text)

        # JSON ps output + service filter
        json_out = io.StringIO()
        with redirect_stdout(json_out):
            mgr.run('ps', ['--json', 'main', 'proxy'])
        payload = json.loads(json_out.getvalue())
        self.assertTrue(payload['panel_available'])
        self.assertEqual([s['service'] for s in payload['services']], ['main', 'proxy'])
        self.assertEqual(payload['services'][0]['health'], 'healthy')
        self.assertEqual(payload['services'][0]['panel']['status'], '运行中')
        self.assertEqual(payload['services'][0]['panel']['status_code'], 3)
        self.assertEqual(payload['services'][0]['panel']['memory_human'], '1.50 GiB')
        self.assertEqual(payload['services'][1]['panel']['status'], '42')
        self.assertEqual(payload['services'][1]['ports'], ['19132->19132/udp', '25565->25565/tcp'])

        # Degraded when panel daemon is unreachable
        docker.exec_map[('mcnet-mcsm-daemon', ('node', '/opt/mcnet/control.cjs', 'status'))] = m.DockerError(500, 'daemon down')
        degraded_out = io.StringIO()
        with redirect_stdout(degraded_out):
            mgr.run('ps', ['--json', 'main'])
        degraded = json.loads(degraded_out.getvalue())
        self.assertFalse(degraded['panel_available'])
        self.assertIsNone(degraded['services'][0]['panel'])
        self.assertEqual(degraded['services'][0]['health'], 'healthy')

        # Invalid option / service rejected
        with self.assertRaisesRegex(ValueError, '未知选项'):
            mgr.run('ps', ['--bad'])
        with self.assertRaisesRegex(ValueError, '未知服务'):
            mgr.run('ps', ['ghost'])

    def test_rcon_protocol_client_auth_multipacket_and_errors(self):
        long_chunk_1 = 'A' * 4050
        long_chunk_2 = 'B' * 120

        def handler(cmd):
            if cmd == 'list':
                return '§aThere are §e2§a players online: §x§f§f§0§0§a§aAlice§r'
            if cmd == 'big':
                return [long_chunk_1, long_chunk_2]
            return ''

        srv = _MockRconServer('s3cr3t', handler, send_pre_auth_empty=True)
        try:
            resp = m.rcon_execute('127.0.0.1', 's3cr3t', 'list', port=srv.port, timeout=3)
            self.assertIn('§aThere are', resp)
            self.assertEqual(m.strip_mc_formatting(resp), 'There are 2 players online: Alice')

            big = m.rcon_execute('127.0.0.1', 's3cr3t', 'big', port=srv.port, timeout=3)
            self.assertEqual(big, long_chunk_1 + long_chunk_2)

            with self.assertRaisesRegex(RuntimeError, 'RCON 密码验证失败'):
                m.rcon_execute('127.0.0.1', 'wrong-pass', 'list', port=srv.port, timeout=3)

            with self.assertRaisesRegex(ValueError, '未配置 RCON_PASSWORD'):
                m.rcon_execute('127.0.0.1', '', 'list', port=srv.port, timeout=3)
        finally:
            srv.close()

    def test_rcon_command_single_raw_all_and_failure_modes(self):
        mgr = _make_manager(_FakeDocker(), env={'RCON_PASSWORD': 'pw'})
        calls = []

        def fake_rcon(service, password, command):
            calls.append((service, password, command))
            if service == 'main':
                return '§aOnline: §eSteve§r\n'
            if service == 'mirror':
                return ''
            return '§7[Create] §bOK'

        # Single target strips § formatting
        with patch.object(m, 'rcon_execute', side_effect=fake_rcon):
            out = io.StringIO()
            with redirect_stdout(out):
                mgr.run('rcon', ['main', 'list'])
            self.assertEqual(out.getvalue().strip(), 'Online: Steve')

            # --raw before or after target preserves § formatting
            out_raw_1 = io.StringIO()
            with redirect_stdout(out_raw_1):
                mgr.run('rcon', ['--raw', 'main', 'list'])
            self.assertEqual(out_raw_1.getvalue().strip(), '§aOnline: §eSteve§r')

            out_raw_2 = io.StringIO()
            with redirect_stdout(out_raw_2):
                mgr.run('rcon', ['main', '--raw', 'say', 'hello', 'world'])
            self.assertEqual(calls[-1], ('main', 'pw', 'say hello world'))
            self.assertEqual(out_raw_2.getvalue().strip(), '§aOnline: §eSteve§r')

            # -- delimiter passes --raw literally as part of command
            out_dash = io.StringIO()
            with redirect_stdout(out_dash):
                mgr.run('rcon', ['main', '--', 'say', '--raw'])
            self.assertEqual(calls[-1], ('main', 'pw', 'say --raw'))
            self.assertEqual(out_dash.getvalue().strip(), 'Online: Steve')

            # Empty response prints clear confirmation
            out_empty = io.StringIO()
            with redirect_stdout(out_empty):
                mgr.run('rcon', ['mirror', 'save-all'])
            self.assertIn('[mirror] 命令已执行（无回执）', out_empty.getvalue())

            # all executes across main, mirror, create in order and labels each
            out_all = io.StringIO()
            with redirect_stdout(out_all):
                mgr.run('rcon', ['all', 'save-all'])
            lines = out_all.getvalue().splitlines()
            self.assertEqual(lines, [
                '[main] Online: Steve',
                '[mirror] 命令已执行（无回执）',
                '[create] [Create] OK',
            ])

        # all continues on partial failure and raises RuntimeError at the end
        def partial_fail(service, password, command):
            if service == 'mirror':
                raise ConnectionRefusedError(61, 'Connection refused')
            return f'§a{service} ok'

        with patch.object(m, 'rcon_execute', side_effect=partial_fail):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaisesRegex(RuntimeError, '部分子服 RCON 执行失败: mirror'):
                    mgr.run('rcon', ['all', 'list'])
            self.assertIn('[main] main ok', out.getvalue())
            self.assertIn('[create] create ok', out.getvalue())
            self.assertIn('[mirror] 执行失败: Connection refused', err.getvalue())

            # Single target failure raises RuntimeError
            with self.assertRaisesRegex(RuntimeError, 'mirror: RCON 执行失败'):
                mgr.run('rcon', ['mirror', 'list'])

        # Argument validation errors
        for bad_args, pattern in (
            ([], '用法: rcon'),
            (['main'], '缺少 RCON 命令'),
            (['main', '   '], '缺少 RCON 命令'),
            (['proxy', 'list'], '无效的 RCON 目标: proxy'),
            (['unknown', 'list'], '无效的 RCON 目标: unknown'),
            (['--bad', 'main', 'list'], '未知选项: --bad'),
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaisesRegex(ValueError, pattern):
                    mgr.run('rcon', bad_args)

    def test_versions_reads_resolved_manifests_handles_stopped_and_missing_files_and_json(self):
        mods_json = json.dumps({
            'mc_version': '1.21.4',
            'loader': 'fabric',
            'fabric_loader_version': '0.16.10',
            'fabric_installer_version': '1.0.1',
            'mods': [
                {'name': 'fabric-api', 'version': '0.115.0+1.21.4', 'filename': 'fabric-api.jar'},
                {'name': 'carpet', 'version': '1.4.161', 'filename': 'carpet.jar'},
            ],
        })
        mcdr_json = json.dumps({
            'mcdr_version': '2.14.3',
            'mcdr_plugins': [
                {'name': 'prime_backup', 'version': '1.11.0', 'filename': 'prime_backup.mcdr'},
            ],
        })
        plugins_json = json.dumps({
            'loader': 'velocity',
            'plugins': [
                {'name': 'geyser', 'version': '2.6.0-b750', 'filename': 'geyser.jar'},
                {'name': 'viaversion', 'version': '5.2.0', 'filename': 'viaversion.jar'},
            ],
        })
        docker = _FakeDocker(
            containers={
                'mcnet-main': {'State': {'Status': 'running', 'Running': True}},
                'mcnet-mirror': {'State': {'Status': 'running', 'Running': True}},
                'mcnet-create': {'State': {'Status': 'exited', 'Running': False}},
                'mcnet-proxy': {'State': {'Status': 'running', 'Running': True}},
            },
            exec_map={
                ('mcnet-main', ('cat', '/opt/server/mods.resolved.json')): mods_json,
                ('mcnet-main', ('cat', '/opt/server/mcdr-plugins.resolved.json')): mcdr_json,
                # mirror is missing mcdr-plugins.resolved.json
                ('mcnet-mirror', ('cat', '/opt/server/mods.resolved.json')): mods_json,
                ('mcnet-mirror', ('cat', '/opt/server/mcdr-plugins.resolved.json')): RuntimeError('No such file'),
                ('mcnet-proxy', ('cat', '/opt/velocity.version')): '3.4.0-SNAPSHOT build 480 (velocity.jar)\n',
                ('mcnet-proxy', ('cat', '/opt/proxy/plugins.resolved.json')): plugins_json,
            },
        )
        mgr = _make_manager(docker)

        # Text output across all 4 game services
        out = io.StringIO()
        with redirect_stdout(out):
            mgr.run('versions', [])
        text = out.getvalue()
        self.assertIn('[main] Minecraft 1.21.4 | Fabric Loader 0.16.10 | MCDR 2.14.3', text)
        self.assertIn('fabric-api: 0.115.0+1.21.4', text)
        self.assertIn('prime_backup: 1.11.0', text)
        self.assertIn('[mirror] Minecraft 1.21.4 | Fabric Loader 0.16.10', text)
        self.assertIn('缺少或无法读取 /opt/server/mcdr-plugins.resolved.json', text)
        self.assertIn('[create] 未运行（状态: exited），跳过版本检查', text)
        self.assertIn('[proxy] Velocity 3.4.0-SNAPSHOT build 480 (velocity.jar)', text)
        self.assertIn('geyser: 2.6.0-b750', text)

        # JSON output with subset filter & dedup
        json_out = io.StringIO()
        with redirect_stdout(json_out):
            mgr.run('versions', ['proxy', 'main', 'proxy', '--json'])
        data = json.loads(json_out.getvalue())
        self.assertEqual([s['service'] for s in data['services']], ['proxy', 'main'])
        self.assertEqual(data['services'][0]['velocity'], '3.4.0-SNAPSHOT build 480 (velocity.jar)')
        self.assertEqual(len(data['services'][0]['plugins']), 2)
        self.assertEqual(data['services'][1]['minecraft'], '1.21.4')
        self.assertEqual(data['services'][1]['mcdr'], '2.14.3')
        self.assertEqual(data['services'][1]['warnings'], [])

        # Invalid service or option rejected
        with self.assertRaisesRegex(ValueError, '不支持查看版本的服务: gateway'):
            mgr.run('versions', ['gateway'])
        with self.assertRaisesRegex(ValueError, '未知选项: --bad'):
            mgr.run('versions', ['--bad'])

    def test_doctor_ok_warn_and_fail_exit_codes_and_json(self):
        def healthy_containers():
            res = {}
            for s in m.SERVICES:
                state = {'Status': 'running', 'Running': True}
                if s in m.GAMES:
                    state['Health'] = {'Status': 'healthy'}
                res['mcnet-' + s] = {'State': state}
            return res

        panel_ok = json.dumps([{'service': s, 'id': s, 'status': 3, 'processType': 'docker'} for s in m.GAMES])

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / '.env').write_text('ONLINE_MODE=true\n', encoding='utf-8')
            conn_file = root / 'data/mcsm/web/data/mcnet-mirror/connection.json'
            conn_file.parent.mkdir(parents=True)
            conn_file.write_text(json.dumps({
                'enable': True, 'url': 'http://mcnet-mcsm-web:23333',
                'uuid': 'mirror-id', 'remote_uuid': 'node-id', 'apikey': 'secret-api-key',
            }), encoding='utf-8')
            wl_file = root / 'data/whitelist/whitelist.json'
            wl_file.parent.mkdir(parents=True)
            wl_file.write_text(json.dumps([{'uuid': '00000000-0000-0000-0000-000000000001', 'name': 'Steve'}]), encoding='utf-8')

            docker = _FakeDocker(
                containers=healthy_containers(),
                networks={'mcnet'},
                exec_map={('mcnet-mcsm-daemon', ('node', '/opt/mcnet/control.cjs', 'status')): panel_ok},
            )
            env = {
                'VELOCITY_FORWARDING_SECRET': 'a' * 48,
                'RCON_PASSWORD': 'b' * 32,
                'ONLINE_MODE': 'true',
                'WHITE_LIST': 'true',
                'MCNET_NETWORK': 'mcnet',
            }

            # 1. All healthy -> ok, exit code 0
            mgr = _make_manager(docker, env=env, env_exists=True)
            with patch.object(m, 'ROOT', root):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = mgr.run('doctor', ['--json'])
                self.assertEqual(code, 0)
                report = json.loads(out.getvalue())
                self.assertEqual(report['status'], 'ok')
                self.assertEqual(report['summary']['fail'], 0)
                self.assertEqual(report['summary']['warn'], 0)
                # Ensure secrets are never leaked in doctor output
                self.assertNotIn('secret-api-key', out.getvalue())
                self.assertNotIn('a' * 48, out.getvalue())

            # 2. Warnings only -> warn, exit code 0 (with actionable hints)
            docker.containers['mcnet-mirror']['State']['Health']['Status'] = 'starting'
            conn_file.unlink()
            wl_file.write_text('[]', encoding='utf-8')
            with patch.object(m, 'ROOT', root):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = mgr.run('doctor', ['--json'])
                self.assertEqual(code, 0)
                report = json.loads(out.getvalue())
                self.assertEqual(report['status'], 'warn')
                self.assertEqual(report['summary']['fail'], 0)
                self.assertGreaterEqual(report['summary']['warn'], 3)
                warn_checks = [c for c in report['checks'] if c['status'] == 'warn']
                self.assertTrue(all(c['hint'] for c in warn_checks))

            # 3. WHITE_LIST=false with players in whitelist -> ok with helpful switch tip
            wl_file.write_text(json.dumps([{'uuid': '00000000-0000-0000-0000-000000000001', 'name': 'Steve'}]), encoding='utf-8')
            mgr_wl_off = _make_manager(docker, env={**env, 'WHITE_LIST': 'false'}, env_exists=True)
            with patch.object(m, 'ROOT', root):
                out = io.StringIO()
                with redirect_stdout(out):
                    mgr_wl_off.run('doctor', ['--json'])
                report = json.loads(out.getvalue())
                wl_check = next(c for c in report['checks'] if c['id'] == 'whitelist.file')
                self.assertEqual(wl_check['status'], 'ok')
                self.assertIn('WHITE_LIST=false', wl_check['message'])
                self.assertIn('whitelist on', wl_check['message'])

            # 4. Failures: placeholder secrets, invalid booleans, missing network, unhealthy/stopped containers, bad connection.json & bad whitelist.json -> exit code 1
            conn_file.write_text('{"enable": true, "url": ""}', encoding='utf-8')
            wl_file.write_text('{not valid json', encoding='utf-8')
            bad_containers = healthy_containers()
            bad_containers['mcnet-main']['State']['Health']['Status'] = 'unhealthy'
            del bad_containers['mcnet-create']
            bad_docker = _FakeDocker(
                containers=bad_containers,
                networks=set(),
                exec_map={('mcnet-mcsm-daemon', ('node', '/opt/mcnet/control.cjs', 'status')): RuntimeError('socket timeout')},
            )
            bad_env = {
                'VELOCITY_FORWARDING_SECRET': 'change-me-to-random-hex',
                'RCON_PASSWORD': 'change-me-rcon',
                'ONLINE_MODE': 'yes',
                'WHITE_LIST': '1',
                'MCNET_NETWORK': 'mcnet',
            }
            bad_mgr = _make_manager(bad_docker, env=bad_env, env_exists=True)
            with patch.object(m, 'ROOT', root):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = bad_mgr.run('doctor', [])
                self.assertEqual(code, 1)
                text = out.getvalue()
                self.assertIn('[FAIL] 密钥配置', text)
                self.assertIn('VELOCITY_FORWARDING_SECRET', text)
                self.assertIn('RCON_PASSWORD', text)
                self.assertIn('[FAIL] 认证与白名单布尔配置', text)
                self.assertIn('[FAIL] Docker 网络', text)
                self.assertIn('[FAIL] 容器 main', text)
                self.assertIn('[FAIL] 容器 create', text)
                self.assertIn('[FAIL] MCSManager 面板连接', text)
                self.assertIn('[FAIL] 镜像服联动凭据', text)
                self.assertIn('[FAIL] 共享白名单', text)
                self.assertIn('建议:', text)
                self.assertIn('汇总:', text)

            # 5. Missing .env handled cleanly in read-only mode
            no_env_mgr = _make_manager(bad_docker, env={}, env_exists=False)
            with patch.object(m, 'ROOT', root):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = no_env_mgr.run('doctor', ['--json'])
                self.assertEqual(code, 1)
                report = json.loads(out.getvalue())
                env_check = next(c for c in report['checks'] if c['id'] == 'env.file')
                self.assertEqual(env_check['status'], 'fail')

            with self.assertRaisesRegex(ValueError, '未知参数'):
                mgr.run('doctor', ['--bogus'])

    def test_mcnet_sh_logs_validation_passthrough_ps_json_and_readonly_commands(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            shutil.copy2(ROOT / 'mcnet.sh', work / 'mcnet.sh')
            shutil.copy2(ROOT / '.env.example', work / '.env.example')
            bin_dir = work / 'bin'
            bin_dir.mkdir()
            log_file = work / 'docker.log'
            fake_docker = bin_dir / 'docker'
            fake_docker.write_text(
                '#!/usr/bin/env bash\n'
                f'printf "%s\\n" "$*" >> "{log_file}"\n'
                'if [ "$1" = "network" ] && [ "$2" = "inspect" ]; then exit "${FAKE_NET_MISSING:-0}"; fi\n'
                'if [ "$1" = "run" ] && [[ "$*" == *"ps --json"* ]]; then printf \'{"services":[]}\\n\'; exit 0; fi\n'
                'if [ "$1" = "run" ] && [[ "$*" == *"doctor"* ]]; then exit "${FAKE_DOCTOR_RC:-0}"; fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)
            env = os.environ.copy()
            env['PATH'] = f"{bin_dir}:{env.get('PATH', '')}"

            # 1. logs defaults, --no-follow, extra args passthrough, and invalid service rejection
            log_cases = [
                (['logs'], 'logs -f --tail=200 mcnet-proxy'),
                (['logs', 'main'], 'logs -f --tail=200 mcnet-main'),
                (['logs', 'main', '--no-follow'], 'logs --tail=200 mcnet-main'),
                (['logs', '--no-follow'], 'logs --tail=200 mcnet-proxy'),
                (['logs', 'main', '--tail=50', '--since', '10m', '--no-follow'], 'logs --tail=50 --since 10m mcnet-main'),
                (['logs', '--since', '10m', 'mirror', '-n', '25'], 'logs -f --since 10m -n 25 mcnet-mirror'),
            ]
            for cli_args, expected_call in log_cases:
                with self.subTest(cli_args=cli_args):
                    log_file.unlink(missing_ok=True)
                    subprocess.run(['bash', str(work / 'mcnet.sh'), *cli_args], cwd=work, env=env, check=True, capture_output=True, text=True)
                    self.assertEqual(log_file.read_text(encoding='utf-8').splitlines(), [expected_call])

            bad_logs = subprocess.run(['bash', str(work / 'mcnet.sh'), 'logs', 'mian'], cwd=work, env=env, capture_output=True, text=True)
            self.assertNotEqual(bad_logs.returncode, 0)
            for svc in ('proxy', 'main', 'mirror', 'create', 'mcsm-web', 'mcsm-daemon', 'gateway'):
                self.assertIn(svc, bad_logs.stderr)

            # 2. doctor / versions / rcon are strictly read-only: no .env created, no network create, no /whitelist mount
            log_file.unlink(missing_ok=True)
            env_missing_net = {**env, 'FAKE_NET_MISSING': '1', 'FAKE_DOCTOR_RC': '1'}
            doc_proc = subprocess.run(['bash', str(work / 'mcnet.sh'), 'doctor', '--json'], cwd=work, env=env_missing_net, capture_output=True, text=True)
            self.assertEqual(doc_proc.returncode, 1)
            self.assertFalse((work / '.env').exists())
            calls = log_file.read_text(encoding='utf-8').splitlines()
            self.assertFalse(any(c.startswith('network create') for c in calls))
            run_call = next(c for c in calls if c.startswith('run '))
            self.assertNotIn('--network ', run_call)
            self.assertNotIn('--env-file', run_call)
            self.assertNotIn('/whitelist', run_call)
            self.assertIn('/mcnet-host/mcnet.py doctor --json', run_call)

            # With placeholder .env present, doctor must NOT overwrite placeholders
            shutil.copy2(ROOT / '.env.example', work / '.env')
            before = (work / '.env').read_text(encoding='utf-8')
            log_file.unlink(missing_ok=True)
            subprocess.run(['bash', str(work / 'mcnet.sh'), 'rcon', 'main', 'list'], cwd=work, env=env, check=True, capture_output=True, text=True)
            self.assertEqual((work / '.env').read_text(encoding='utf-8'), before)
            calls = log_file.read_text(encoding='utf-8').splitlines()
            run_call = next(c for c in calls if c.startswith('run '))
            self.assertIn('--network mcnet', run_call)
            self.assertIn('--env-file .env', run_call)
            self.assertIn('/mcnet-host/mcnet.py rcon main list', run_call)

            log_file.unlink(missing_ok=True)
            subprocess.run(['bash', str(work / 'mcnet.sh'), 'versions', 'main', '--json'], cwd=work, env=env, check=True, capture_output=True, text=True)
            run_call = next(c for c in log_file.read_text(encoding='utf-8').splitlines() if c.startswith('run '))
            self.assertIn('/mcnet-host/mcnet.py versions main --json', run_call)

            # 3. ps --json suppresses init banner so stdout stays pure JSON
            ps_json = subprocess.run(['bash', str(work / 'mcnet.sh'), 'ps', '--json'], cwd=work, env=env, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(ps_json.stdout), {'services': []})

    def test_bash_powershell_help_entrypoints_and_readme_consistency(self):
        sh_help = subprocess.run(['bash', str(ROOT / 'mcnet.sh'), 'help'], capture_output=True, text=True, check=True).stdout
        ps1 = (ROOT / 'mcnet.ps1').read_text(encoding='utf-8')
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')

        # Help text parity between mcnet.sh and mcnet.ps1
        for token in ('ps [--json]', '--no-follow', 'rcon', 'versions', 'doctor', 'proxy、main、mirror、create、mcsm-web、mcsm-daemon、gateway'):
            self.assertIn(token, sh_help, msg=f'mcnet.sh help missing {token}')
            self.assertIn(token, ps1, msg=f'mcnet.ps1 missing {token}')

        # PowerShell dispatches rcon/versions/doctor to read-only ManagerReadOnly and quiets Init for ps --json
        self.assertIn('function ManagerReadOnly', ps1)
        self.assertRegex(ps1, r"\{\$_ -in 'rcon','versions','doctor'\}\s*\{\s*ManagerReadOnly \$Command @Arguments\s*\}")
        self.assertIn("if ($args -contains '--json') { Init -Quiet } else { Init }", ps1)

        # README documents all upgraded workflows consistently
        for snippet in ('./mcnet.sh ps --json', './mcnet.sh rcon main list', './mcnet.sh rcon all save-all',
                        './mcnet.sh versions', './mcnet.sh doctor', './mcnet.sh logs main --no-follow'):
            self.assertIn(snippet, readme, msg=f'README.md missing {snippet}')


if __name__ == '__main__': unittest.main()
