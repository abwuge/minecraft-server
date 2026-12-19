import copy
import importlib.util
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
            self.assertIn('-o config/gateway/Caddyfile.tmp', text)
            self.assertIn('mv config/gateway/Caddyfile.tmp config/gateway/Caddyfile', text)
            self.assertNotRegex(text, r'-o config/gateway/Caddyfile(?:\s|$)')

        for ps_name in ('install.ps1', 'mcnet.ps1'):
            text = (ROOT / ps_name).read_text(encoding='utf-8')
            self.assertIn("-OutFile 'config/gateway/Caddyfile.tmp'", text)
            self.assertIn("Move-Item -Force 'config/gateway/Caddyfile.tmp' 'config/gateway/Caddyfile'", text)
            self.assertNotIn("-OutFile 'config/gateway/Caddyfile'", text)

        wf = (ROOT / '.github/workflows/build-images.yml').read_text(encoding='utf-8')
        self.assertNotIn('scripts/mcsm-container.cjs', wf)
        self.assertIn('bash -n install.sh mcnet.sh proxy/entrypoint.sh shared/entrypoint.sh', wf)
        self.assertIn("'install.ps1'", wf)
        self.assertIn("'mcnet.ps1'", wf)

        gitignore_lines = [
            line.strip()
            for line in (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        ]
        self.assertIn('__pycache__/', gitignore_lines)
        self.assertIn('*.py[cod]', gitignore_lines)


if __name__ == '__main__': unittest.main()
