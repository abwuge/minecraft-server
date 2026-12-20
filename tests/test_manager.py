import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tempfile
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
        # clean-data exits 1 when cancelled and checks Test-Path before Remove-Item
        self.assertRegex(
            ps1,
            r"'clean-data'\s*\{[^}]*Read-Host[^}]*-ne 'YES'\)\s*\{\s*exit 1\s*\}[^}]*Manager down[^}]*if \(Test-Path 'data'\)\s*\{\s*Remove-Item -Recurse -Force 'data'\s*\}",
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


if __name__ == '__main__': unittest.main()
