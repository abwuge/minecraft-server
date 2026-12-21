#!/usr/bin/env python3
"""安装和更新 MCSManager 管理的原生 Docker 实例。"""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

ROOT = Path('/mcnet-host')
GAMES = ('main', 'mirror', 'create', 'proxy')
SUBSERVERS = ('main', 'mirror', 'create')
PANELS = ('mcsm-daemon', 'mcsm-web')
SERVICES = (*GAMES, *PANELS, 'gateway')
PANEL_STATUS_LABELS = {
    -1: '忙碌',
    0: '已停止',
    1: '停止中',
    2: '启动中',
    3: '运行中',
}
PLACEHOLDER_SECRETS = {
    'VELOCITY_FORWARDING_SECRET': 'change-me-to-random-hex',
    'RCON_PASSWORD': 'change-me-rcon',
}
MC_FORMAT_RE = re.compile(r'§[0-9a-fk-orxA-FK-ORX]')


class DockerError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Connection(http.client.HTTPConnection):
    def __init__(self, timeout=240):
        super().__init__('localhost', timeout=timeout)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


class Docker:
    def _connect(self, timeout=240):
        return Connection(timeout=timeout)

    def request(self, method, path, data=None, raw=False, timeout=240):
        connection = self._connect(timeout=timeout)
        try:
            body = json.dumps(data).encode() if data is not None else None
            connection.request(method, path, body, {'Content-Type': 'application/json'})
            response = connection.getresponse()
            payload = response.read()
            if response.status >= 400:
                try: message = json.loads(payload)['message']
                except (ValueError, KeyError): message = payload.decode(errors='replace')
                raise DockerError(response.status, message)
            return payload if raw else json.loads(payload) if payload else None
        finally:
            connection.close()

    def inspect(self, name):
        try: return self.request('GET', '/containers/' + quote(name, safe='') + '/json')
        except DockerError as error:
            if error.status == 404: return None
            raise

    def stop(self, name):
        info = self.inspect(name)
        if info and info['State']['Running']:
            try: self.request('POST', '/containers/' + quote(name, safe='') + '/stop?t=60')
            except DockerError as error:
                if error.status not in (304, 404): raise

    def remove(self, name):
        try: self.request('DELETE', '/containers/' + quote(name, safe=''))
        except DockerError as error:
            if error.status != 404:
                info = self.inspect(name)
                if error.status != 409 or (info and info['State']['Running']): raise

    def pull(self, image, timeout=240):
        print('[pull] ' + image, flush=True)
        connection = self._connect(timeout=timeout)
        try:
            path = '/images/create?' + urlencode({'fromImage': image})
            connection.request('POST', path, None, {'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status >= 400:
                payload = response.read()
                try: message = json.loads(payload)['message']
                except (ValueError, KeyError): message = payload.decode(errors='replace')
                raise DockerError(response.status, message)
            while True:
                line = response.readline()
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                item = json.loads(text)
                if 'error' in item:
                    raise RuntimeError(item['error'])
        finally:
            connection.close()

    def image_id(self, image):
        return self.request('GET', '/images/' + quote(image, safe='') + '/json')['Id']

    def execute(self, name, command):
        result = self.request('POST', '/containers/' + quote(name, safe='') + '/exec', {
            'Cmd': command, 'AttachStdout': True, 'AttachStderr': True})
        exec_id = quote(result['Id'], safe='')
        output = self.request('POST', '/exec/' + exec_id + '/start',
                              {'Detach': False, 'Tty': False}, raw=True)
        text = demux(output).decode(errors='replace')
        status = self.request('GET', '/exec/' + exec_id + '/json')['ExitCode']
        if status: raise RuntimeError(text.strip() or 'Container command failed')
        return text


def demux(data):
    result = bytearray()
    while data:
        if len(data) < 8: raise RuntimeError('Incomplete Docker output')
        length = struct.unpack('>I', data[4:8])[0]
        if len(data) < 8 + length: raise RuntimeError('Incomplete Docker output frame')
        result.extend(data[8:8 + length])
        data = data[8 + length:]
    return bytes(result)


def read_env():
    result = {}
    for line in (ROOT / '.env').read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            result[key.strip()] = value.strip()
    return result


def timezone_name(value, mapping_file=Path('/opt/mcnet/windows-timezones.json')):
    value = value.strip() or 'Etc/UTC'
    if mapping_file.exists():
        value = json.loads(mapping_file.read_text()).get(value, value)
    ZoneInfo(value)
    return value


def image(env, service):
    return env.get('IMAGE_' + service.upper().replace('-', '_')) or \
        f"ghcr.io/{env.get('GHCR_OWNER') or 'abwuge'}/mc-{service}:{env.get('IMAGE_TAG') or 'latest'}"


def game_changed(info, config, image_id):
    if not info or info.get('Image') != image_id: return True
    if info['Config'].get('Labels', {}).get('com.docker.compose.project'): return True
    if not info['Config'].get('Labels', {}).get('mcsmanager.instance.uuid'): return True
    actual_env = set(info['Config'].get('Env') or [])
    if not set(config['docker']['env']).issubset(actual_env): return True
    mounts = {m['Destination']: m['Source'] for m in info.get('Mounts', [])}
    for bind in config['docker']['extraVolumes']:
        source, target = bind.split('|', 1)
        if mounts.get(target) != source: return True
    if info['HostConfig']['NetworkMode'] != config['docker']['networkMode']: return True
    wanted_ports = {}
    for mapping in config['docker']['ports']:
        port, protocol = mapping.rsplit('/', 1)
        host, private = port.rsplit(':', 1)
        wanted_ports[private + '/' + protocol] = [{'HostIp': '', 'HostPort': host}]
    return (info['HostConfig'].get('PortBindings') or {}) != wanted_ports


def panel_ready(states, containers):
    if len(states) != len(GAMES): return False
    for state in states:
        info = containers.get(state['service'])
        if info and info['State']['Running'] and \
                info['Config'].get('Labels', {}).get('mcsmanager.instance.uuid') == state['id'] and \
                state['status'] != 3:
            return False
    return True


def panel_status_label(status):
    if status is None:
        return '未知'
    return PANEL_STATUS_LABELS.get(status, str(status))


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def format_bytes(value):
    if not _is_number(value) or value < 0:
        return None
    if value >= 1024 ** 3:
        return f'{value / (1024 ** 3):.2f} GiB'
    if value >= 1024 ** 2:
        return f'{value / (1024 ** 2):.1f} MiB'
    if value >= 1024:
        return f'{value / 1024:.1f} KiB'
    return f'{int(value)} B'


def format_ports(info):
    if not info:
        return []
    bindings = (info.get('NetworkSettings') or {}).get('Ports') or {}
    if not any(v for v in bindings.values() if v):
        bindings = (info.get('HostConfig') or {}).get('PortBindings') or {}

    def sort_key(item):
        port_part, _, proto = item.partition('/')
        try:
            return (int(port_part), proto)
        except ValueError:
            return (1 << 30, item)

    ports = []
    seen = set()
    for container_port in sorted(bindings, key=sort_key):
        entries = bindings.get(container_port) or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            host_port = str(entry.get('HostPort') or '').strip()
            if not host_port:
                continue
            host_ip = str(entry.get('HostIp') or '').strip()
            prefix = '' if host_ip in ('', '0.0.0.0', '::') else host_ip + ':'
            mapping = f'{prefix}{host_port}->{container_port}'
            if mapping not in seen:
                seen.add(mapping)
                ports.append(mapping)
    return ports


def strip_mc_formatting(text):
    return MC_FORMAT_RE.sub('', text)


def _rcon_receive(sock):
    def exact(length):
        data = b''
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            if not chunk:
                raise ConnectionError('RCON 连接已关闭')
            data += chunk
        return data
    size = struct.unpack('<i', exact(4))[0]
    if not 10 <= size <= 1048576:
        raise ConnectionError('RCON 返回无效数据')
    packet = exact(size)
    identity, kind = struct.unpack('<ii', packet[:8])
    return identity, kind, packet[8:-2]


def _rcon_send(sock, identity, kind, text):
    payload = struct.pack('<ii', identity, kind) + text.encode('utf-8') + b'\0\0'
    sock.sendall(struct.pack('<i', len(payload)) + payload)


def rcon_execute(service, password, command, port=25575, timeout=8):
    if not password:
        raise ValueError('未配置 RCON_PASSWORD，请检查 .env 后重试')
    try:
        sock = socket.create_connection((service, port), timeout=timeout)
    except socket.gaierror:
        if service in SUBSERVERS:
            sock = socket.create_connection(('mcnet-' + service, port), timeout=timeout)
        else:
            raise
    with sock:
        sock.settimeout(timeout)
        _rcon_send(sock, 1, 3, password)
        for _ in range(3):
            identity, kind, _ = _rcon_receive(sock)
            if identity == -1:
                raise RuntimeError('RCON 密码验证失败')
            if kind == 2:
                break
        else:
            raise RuntimeError('RCON 没有返回认证结果')
        _rcon_send(sock, 2, 2, command)
        identity, _, raw_body = _rcon_receive(sock)
        if identity != 2:
            raise RuntimeError('RCON 响应不匹配')
        chunks = [raw_body]
        if len(raw_body) >= 4000:
            sock.settimeout(0.15)
            try:
                while True:
                    next_id, _, more = _rcon_receive(sock)
                    if next_id != 2:
                        break
                    chunks.append(more)
                    if len(more) < 4000:
                        break
            except (socket.timeout, TimeoutError, ConnectionError):
                pass
            finally:
                sock.settimeout(timeout)
        return b''.join(chunks).decode('utf-8', errors='replace')


class Manager:
    def __init__(self, docker=None, require_env=True):
        self.docker = docker or Docker()
        self.env_exists = (ROOT / '.env').exists()
        self.env = read_env() if (self.env_exists or require_env) else {}
        self.tz_error = None
        try:
            self.env['TZ'] = timezone_name(self.env.get('TZ') or os.environ.get('MCNET_HOST_TIMEZONE') or 'Etc/UTC')
        except Exception as error:
            if require_env:
                raise
            self.tz_error = str(error)
            self.env['TZ'] = 'Etc/UTC'
        helper = self.docker.inspect(os.environ['HOSTNAME'])
        self.source = next(m['Source'] for m in helper['Mounts'] if m['Destination'] == '/mcnet-host')
        self.env.update(MCNET_DATA_PATH=self.source + '/data', MCNET_NETWORK=self.env.get('MCNET_NETWORK') or 'mcnet')
        self.data_path_mismatch = None
        existing = self.docker.inspect('mcnet-mcsm-daemon')
        if existing:
            data = next((m['Source'] for m in existing['Mounts'] if m['Destination'] == '/mcnet-data'), None)
            if data and data != self.env['MCNET_DATA_PATH']:
                if require_env:
                    raise ValueError('已有部署的数据目录为 ' + data + '，请在对应部署目录执行更新')
                self.data_path_mismatch = (data, self.env['MCNET_DATA_PATH'])

    def control(self, command, services=()):
        return self.docker.execute('mcnet-mcsm-daemon', ['node', '/opt/mcnet/control.cjs', command, *services])

    def wait(self, condition, description, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if condition(): return
            except (DockerError, RuntimeError): pass
            time.sleep(2)
        raise RuntimeError('等待超时: ' + description)

    def ensure_network(self):
        name = self.env['MCNET_NETWORK']
        try: self.docker.request('GET', '/networks/' + quote(name, safe=''))
        except DockerError as error:
            if error.status != 404: raise
            self.docker.request('POST', '/networks/create', {'Name': name, 'Driver': 'bridge'})

    def panel_spec(self, service):
        daemon = service == 'mcsm-daemon'
        data = self.env['MCNET_DATA_PATH']
        if daemon:
            environment = {
                'MCNET_DATA_PATH': self.env['MCNET_DATA_PATH'],
                'MCNET_NETWORK': self.env['MCNET_NETWORK'],
                'TZ': self.env['TZ'],
            }
            mounts = [(data + '/mcsm/daemon/data', '/opt/mcsmanager/daemon/data'),
                      (data + '/mcsm/daemon/logs', '/opt/mcsmanager/daemon/logs'),
                      (data, '/mcnet-data'), (data, data),
                      (self.source + '/.env', '/mcnet-env'), ('/var/run/docker.sock', '/var/run/docker.sock')]
        else:
            environment = {k: v for k, v in self.env.items() if k.startswith('MCSM_')}
            environment['TZ'] = self.env['TZ']
            mounts = [(data + '/mcsm/web/data', '/opt/mcsmanager/web/data'),
                      (data + '/mcsm/web/logs', '/opt/mcsmanager/web/logs'),
                      (data + '/mcsm/web/upload_files', '/opt/mcsmanager/web/public/upload_files'),
                      (data + '/mcsm/daemon/data', '/mcnet-daemon-data')]
        return {'Image': image(self.env, service), 'Env': [k + '=' + v for k, v in sorted(environment.items())],
                'HostConfig': {
                    'RestartPolicy': {'Name': 'unless-stopped'}, 'NetworkMode': self.env['MCNET_NETWORK'],
                    'ExtraHosts': ['host.docker.internal:host-gateway'],
                    'Mounts': [{'Type': 'bind', 'Source': source, 'Target': target,
                                'ReadOnly': target in ('/mcnet-env', '/mcnet-daemon-data')}
                               for source, target in mounts] + self.timezone_mounts()}}

    def timezone_mounts(self):
        timezone = self.env['TZ']
        return [{'Type': 'bind', 'Source': self.env['MCNET_DATA_PATH'] + '/timezone',
                 'Target': target, 'ReadOnly': True}
                for target in ('/etc/localtime', '/usr/share/zoneinfo/' + timezone)]

    def gateway_spec(self):
        public_url = (self.env.get('MCSM_PUBLIC_URL') or '').strip()
        if public_url:
            parsed = urlparse(public_url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise ValueError('MCSM_PUBLIC_URL 必须以 http:// 或 https:// 开头并包含有效主机名')
            hostname = parsed.hostname
        else:
            hostname = 'localhost'
        return {'Image': 'caddy:2-alpine', 'Env': ['MCSM_HOST=' + hostname, 'TZ=' + self.env['TZ']],
                'ExposedPorts': {'80/tcp': {}, '443/tcp': {}, '443/udp': {}}, 'HostConfig': {
                    'RestartPolicy': {'Name': 'unless-stopped'}, 'NetworkMode': self.env['MCNET_NETWORK'],
                    'PortBindings': {p: [{'HostPort': p.split('/')[0]}] for p in ('80/tcp', '443/tcp', '443/udp')},
                    'Mounts': [{'Type': 'bind', 'Source': self.source + '/config/gateway/Caddyfile',
                                'Target': '/etc/caddy/Caddyfile', 'ReadOnly': True},
                               {'Type': 'bind', 'Source': self.source + '/data/gateway/data', 'Target': '/data'},
                               {'Type': 'bind', 'Source': self.source + '/data/gateway/config', 'Target': '/config'}] + self.timezone_mounts()}}

    def ensure_panel(self, service):
        spec = self.gateway_spec() if service == 'gateway' else self.panel_spec(service)
        content = (ROOT / 'config/gateway/Caddyfile').read_text() if service == 'gateway' else ''
        digest = hashlib.sha256((json.dumps(spec, sort_keys=True) + content).encode()).hexdigest()
        name = 'mcnet-' + service
        existing = self.docker.inspect(name)
        if existing and (existing['Config'].get('Labels', {}).get('mcnet.config') != digest or
                         existing['Image'] != self.docker.image_id(spec['Image'])):
            self.docker.stop(name); self.docker.remove(name); existing = None
        if not existing:
            spec['Labels'] = {'mcnet.config': digest, 'mcnet.service': service}
            self.docker.request('POST', '/containers/create?' + urlencode({'name': name}), spec)
        if not existing or not existing['State']['Running']:
            self.docker.request('POST', '/containers/' + quote(name, safe='') + '/start')

    def require_daemon(self, services=()):
        daemon = self.docker.inspect('mcnet-mcsm-daemon')
        if not daemon or not daemon.get('State', {}).get('Running'):
            raise RuntimeError('mcsm-daemon 未运行，无法通过面板重建游戏服；请先执行 up 启动面板')
        if services:
            self.control('status', services)

    def stop_game(self, service):
        daemon = self.docker.inspect('mcnet-mcsm-daemon')
        if not daemon or not daemon.get('State', {}).get('Running'):
            raise RuntimeError('mcsm-daemon 未运行，已取消删除游戏服容器 ' + service)
        name = 'mcnet-' + service
        self.docker.stop(name)
        self.docker.remove(name)
        self.wait(lambda: not self.docker.inspect(name) and
                  all(i['status'] == 0 for i in json.loads(self.control('status', [service]))),
                  service + ' 面板关闭')

    def start_game(self, service):
        self.control('start', [service])
        def running():
            info = self.docker.inspect('mcnet-' + service)
            return info and info['State']['Running'] and \
                info['State'].get('Health', {}).get('Status', 'healthy') == 'healthy'
        self.wait(running, service + ' 启动')

    def up(self, services, pull=False):
        for role in (*GAMES, *PANELS):
            for sub in ('', 'server') if role in GAMES else ('data', 'logs', 'upload_files'):
                (ROOT / 'data' / (role if role in GAMES else role.replace('mcsm-', 'mcsm/')) / sub).mkdir(parents=True, exist_ok=True)
        (ROOT / 'data/whitelist').mkdir(parents=True, exist_ok=True)
        for sub in ('data', 'config'): (ROOT / 'data/gateway' / sub).mkdir(parents=True, exist_ok=True)
        (ROOT / 'data/timezone').write_bytes((Path('/usr/share/zoneinfo') / self.env['TZ']).read_bytes())
        self.ensure_network()
        for service in (*PANELS, *GAMES):
            selected = service in PANELS or service in services
            if not selected: continue
            if pull: self.docker.pull(image(self.env, service))
            else:
                try: self.docker.image_id(image(self.env, service))
                except DockerError as error:
                    if error.status != 404: raise
                    self.docker.pull(image(self.env, service))
        if pull: self.docker.pull('caddy:2-alpine')
        else:
            try: self.docker.image_id('caddy:2-alpine')
            except DockerError as error:
                if error.status != 404: raise
                self.docker.pull('caddy:2-alpine')
        self.ensure_panel('mcsm-daemon')
        # 节点认证就绪后，原生实例仍会依次接管；等待接管完成再发启动请求。
        self.wait(lambda: panel_ready(json.loads(self.control('status')),
                  {s: self.docker.inspect('mcnet-' + s) for s in GAMES}), 'MCSManager 实例接管')
        self.control('sync')
        self.ensure_panel('mcsm-web')
        self.wait(lambda: self.docker.execute('mcnet-mcsm-web', ['node', '-e',
                  "process.stdout.write(require('fs').existsSync('data/mcnet-mirror/connection.json') ? 'ready' : '')"]).strip() == 'ready',
                  '镜像服控制配置')
        self.ensure_panel('gateway')
        configurations = json.loads(self.control('config'))
        for service in GAMES:
            if service not in services: continue
            info = self.docker.inspect('mcnet-' + service)
            if game_changed(info, configurations[service], self.docker.image_id(image(self.env, service))):
                self.stop_game(service)
            self.start_game(service)
        if all(self.docker.inspect('mcnet-' + s) for s in GAMES[:3]):
            try:
                self.runtime(['whitelist', 'sync'])
            except (subprocess.CalledProcessError, RuntimeError, OSError) as error:
                print(f'[warn] 白名单同步失败（{error}），已保留现有白名单；可稍后执行 whitelist sync', file=sys.stderr)
        # 旧 Compose 文件不再是服务配置入口。
        (ROOT / 'compose.yaml').unlink(missing_ok=True)
        self.status()

    def runtime(self, args):
        os.environ.update(self.env)
        subprocess.run([sys.executable, '/opt/mcnet/runtime.py', *args], check=True)

    def status(self, services=SERVICES, as_json=False):
        panel_available = True
        try:
            states = {i['service']: i for i in json.loads(self.control('status'))}
        except (DockerError, RuntimeError, ValueError):
            states = {}
            panel_available = False
        items = []
        for service in services:
            container = 'mcnet-' + service
            info = self.docker.inspect(container)
            state = (info.get('State') or {}) if info else {}
            container_status = state.get('Status', 'stopped') if info else 'stopped'
            running = bool(state.get('Running'))
            raw_health = (state.get('Health') or {}).get('Status')
            health = raw_health if raw_health and raw_health != 'none' else None
            ports = format_ports(info)
            panel = states.get(service)
            panel_info = None
            if panel:
                code = panel.get('status')
                cpu = panel.get('cpu') if _is_number(panel.get('cpu')) else None
                mem = panel.get('memory') if _is_number(panel.get('memory')) and panel.get('memory') >= 0 else None
                panel_info = {
                    'id': panel.get('id'),
                    'status_code': code,
                    'status': panel_status_label(code),
                    'process_type': panel.get('processType'),
                    'cpu': cpu,
                    'memory': mem,
                    'memory_human': format_bytes(mem),
                }
            items.append({
                'service': service,
                'container': container,
                'status': container_status,
                'running': running,
                'health': health,
                'ports': ports,
                'panel': panel_info,
            })
        if as_json:
            print(json.dumps({'panel_available': panel_available, 'services': items}, ensure_ascii=False, indent=2))
            return
        for item in items:
            status_text = f"{item['status']} ({item['health']})" if item['health'] else item['status']
            parts = [f"{item['service']}: {status_text}"]
            panel_info = item['panel']
            if panel_info:
                parts.append(f"面板状态 {panel_info['status']}")
                if panel_info['process_type']:
                    parts.append(str(panel_info['process_type']))
                show_usage = (
                    item['running']
                    or panel_info['status_code'] == 3
                    or (panel_info['cpu'] is not None and panel_info['cpu'] > 0)
                    or (panel_info['memory'] is not None and panel_info['memory'] > 0)
                )
                usage = []
                if show_usage and panel_info['cpu'] is not None:
                    usage.append(f"CPU {panel_info['cpu']:.1f}%")
                if show_usage and panel_info['memory_human'] is not None:
                    usage.append(f"内存 {panel_info['memory_human']}")
                if usage:
                    parts.append(' / '.join(usage))
            if item['ports']:
                parts.append('端口 ' + ', '.join(item['ports']))
            print('；'.join(parts))

    def rcon(self, args):
        usage = '用法: rcon [--raw] <main|mirror|create|all> <命令...>'
        raw = False
        tokens = list(args)
        while tokens and tokens[0].startswith('-'):
            flag = tokens.pop(0)
            if flag == '--raw':
                raw = True
            elif flag == '--':
                break
            else:
                raise ValueError(f'未知选项: {flag}；{usage}')
        if not tokens:
            raise ValueError(usage)
        target = tokens.pop(0)
        if target not in (*SUBSERVERS, 'all'):
            raise ValueError(f'无效的 RCON 目标: {target}（可选: main、mirror、create、all）')
        while tokens and tokens[0].startswith('-'):
            if tokens[0] == '--raw':
                raw = True
                tokens.pop(0)
            elif tokens[0] == '--':
                tokens.pop(0)
                break
            else:
                break
        command = ' '.join(tokens).strip()
        if not command:
            raise ValueError(f'缺少 RCON 命令；{usage}')
        password = self.env.get('RCON_PASSWORD') or os.environ.get('RCON_PASSWORD') or ''
        if not password:
            raise ValueError('未配置 RCON_PASSWORD，请检查 .env 后重试')
        targets = list(SUBSERVERS) if target == 'all' else [target]
        failed = []
        for service in targets:
            try:
                response = rcon_execute(service, password, command)
            except (OSError, RuntimeError, ValueError) as error:
                detail = getattr(error, 'strerror', None) or str(error) or type(error).__name__
                if target == 'all':
                    print(f'[{service}] 执行失败: {detail}', file=sys.stderr)
                    failed.append(service)
                    continue
                raise RuntimeError(f'{service}: RCON 执行失败（{detail}）') from error
            text = response if raw else strip_mc_formatting(response)
            text = text.replace('\r\n', '\n').rstrip('\n')
            if target == 'all':
                if not text:
                    print(f'[{service}] 命令已执行（无回执）')
                elif '\n' in text:
                    print(f'[{service}]\n{text}')
                else:
                    print(f'[{service}] {text}')
            else:
                if text:
                    print(text)
                else:
                    print(f'[{service}] 命令已执行（无回执）')
        if failed:
            raise RuntimeError('部分子服 RCON 执行失败: ' + ', '.join(failed))

    def _read_container_file(self, container, path):
        try:
            return self.docker.execute(container, ['cat', path]), None
        except (DockerError, RuntimeError) as error:
            return None, str(error)

    def versions(self, args):
        as_json = False
        selected = []
        for arg in args:
            if arg == '--json':
                as_json = True
            elif arg.startswith('-'):
                raise ValueError(f'未知选项: {arg}')
            elif arg not in GAMES:
                raise ValueError(f'不支持查看版本的服务: {arg}（可选: main、mirror、create、proxy）')
            elif arg not in selected:
                selected.append(arg)
        targets = selected or list(GAMES)

        def normalize_packages(entries):
            if not isinstance(entries, list):
                return []
            result = []
            for item in entries:
                if isinstance(item, dict):
                    result.append({
                        'name': item.get('name') or item.get('filename') or 'unknown',
                        'version': item.get('version') or 'unknown',
                        'filename': item.get('filename'),
                    })
            return result

        records = []
        for service in targets:
            container = 'mcnet-' + service
            info = self.docker.inspect(container)
            running = bool(info and info.get('State', {}).get('Running'))
            status = (info.get('State') or {}).get('Status', 'stopped') if info else 'stopped'
            if not running:
                records.append({
                    'service': service,
                    'container': container,
                    'running': False,
                    'status': status,
                    'warnings': [f'容器未运行（状态: {status}）'],
                })
                continue
            warnings = []
            if service == 'proxy':
                vel_text, vel_err = self._read_container_file(container, '/opt/velocity.version')
                velocity = vel_text.strip() if vel_text is not None else None
                if vel_err:
                    warnings.append(f'缺少或无法读取 /opt/velocity.version: {vel_err}')
                plug_text, plug_err = self._read_container_file(container, '/opt/proxy/plugins.resolved.json')
                plugins = None
                loader = None
                if plug_err:
                    warnings.append(f'缺少或无法读取 /opt/proxy/plugins.resolved.json: {plug_err}')
                else:
                    try:
                        parsed = json.loads(plug_text)
                        loader = parsed.get('loader')
                        plugins = normalize_packages(parsed.get('plugins'))
                    except (ValueError, AttributeError) as error:
                        warnings.append(f'解析 /opt/proxy/plugins.resolved.json 失败: {error}')
                records.append({
                    'service': service,
                    'container': container,
                    'running': True,
                    'status': status,
                    'velocity': velocity,
                    'loader': loader,
                    'plugins': plugins,
                    'warnings': warnings,
                })
            else:
                mods_text, mods_err = self._read_container_file(container, '/opt/server/mods.resolved.json')
                minecraft = loader = fabric_loader = fabric_installer = None
                mods = None
                if mods_err:
                    warnings.append(f'缺少或无法读取 /opt/server/mods.resolved.json: {mods_err}')
                else:
                    try:
                        parsed = json.loads(mods_text)
                        minecraft = parsed.get('mc_version')
                        loader = parsed.get('loader')
                        fabric_loader = parsed.get('fabric_loader_version')
                        fabric_installer = parsed.get('fabric_installer_version')
                        mods = normalize_packages(parsed.get('mods'))
                    except (ValueError, AttributeError) as error:
                        warnings.append(f'解析 /opt/server/mods.resolved.json 失败: {error}')
                mcdr_text, mcdr_err = self._read_container_file(container, '/opt/server/mcdr-plugins.resolved.json')
                mcdr = None
                mcdr_plugins = None
                if mcdr_err:
                    warnings.append(f'缺少或无法读取 /opt/server/mcdr-plugins.resolved.json: {mcdr_err}')
                else:
                    try:
                        parsed = json.loads(mcdr_text)
                        mcdr = parsed.get('mcdr_version')
                        mcdr_plugins = normalize_packages(parsed.get('mcdr_plugins'))
                    except (ValueError, AttributeError) as error:
                        warnings.append(f'解析 /opt/server/mcdr-plugins.resolved.json 失败: {error}')
                records.append({
                    'service': service,
                    'container': container,
                    'running': True,
                    'status': status,
                    'minecraft': minecraft,
                    'loader': loader,
                    'fabric_loader': fabric_loader,
                    'fabric_installer': fabric_installer,
                    'mcdr': mcdr,
                    'mods': mods,
                    'mcdr_plugins': mcdr_plugins,
                    'warnings': warnings,
                })

        if as_json:
            print(json.dumps({'services': records}, ensure_ascii=False, indent=2))
            return

        for rec in records:
            if not rec['running']:
                print(f"[{rec['service']}] 未运行（状态: {rec['status']}），跳过版本检查")
                continue
            if rec['service'] == 'proxy':
                print(f"[proxy] Velocity {rec['velocity'] or '未知'}")
                if rec['plugins'] is not None:
                    print(f"  Velocity 插件 ({len(rec['plugins'])}):")
                    for pkg in rec['plugins']:
                        print(f"    - {pkg['name']}: {pkg['version']}")
            else:
                header = []
                if rec['minecraft']:
                    header.append(f"Minecraft {rec['minecraft']}")
                if rec['fabric_loader']:
                    header.append(f"Fabric Loader {rec['fabric_loader']}")
                if rec['mcdr']:
                    header.append(f"MCDR {rec['mcdr']}")
                print(f"[{rec['service']}] {' | '.join(header) if header else '版本信息不可用'}")
                if rec['mods'] is not None:
                    print(f"  Mod ({len(rec['mods'])}):")
                    for pkg in rec['mods']:
                        print(f"    - {pkg['name']}: {pkg['version']}")
                if rec['mcdr_plugins'] is not None:
                    print(f"  MCDR 插件 ({len(rec['mcdr_plugins'])}):")
                    for pkg in rec['mcdr_plugins']:
                        print(f"    - {pkg['name']}: {pkg['version']}")
            for warning in rec['warnings']:
                print(f"  [提示] {warning}")

    def doctor(self, args):
        as_json = False
        for arg in args:
            if arg == '--json':
                as_json = True
            else:
                raise ValueError(f'未知参数: {arg}；用法: doctor [--json]')

        checks = []

        def add(check_id, category, name, status, message, hint=None):
            checks.append({
                'id': check_id,
                'category': category,
                'name': name,
                'status': status,
                'message': message,
                'hint': hint,
            })

        # 1. .env 关键项检查
        env_exists = getattr(self, 'env_exists', (ROOT / '.env').exists())
        if not env_exists:
            add('env.file', 'env', '.env 配置文件', 'fail', '未找到 .env 配置文件',
                '运行 ./mcnet.sh init 生成 .env 后再执行 ./mcnet.sh up')
        else:
            add('env.file', 'env', '.env 配置文件', 'ok', '.env 已存在')
            bad_secrets = [
                key for key, placeholder in PLACEHOLDER_SECRETS.items()
                if self.env.get(key, '').strip() in ('', placeholder)
            ]
            if bad_secrets:
                add('env.secrets', 'env', '密钥配置', 'fail',
                    '以下密钥为空或仍为默认占位值: ' + '、'.join(bad_secrets),
                    '运行 ./mcnet.sh init 生成随机密钥，然后执行 ./mcnet.sh up 应用配置')
            else:
                add('env.secrets', 'env', '密钥配置', 'ok',
                    'VELOCITY_FORWARDING_SECRET 与 RCON_PASSWORD 已配置非默认密钥')

            invalid_bools = []
            empty_bools = []
            for key in ('ONLINE_MODE', 'WHITE_LIST'):
                val = self.env.get(key, '').strip()
                if not val:
                    empty_bools.append(key)
                elif val.lower() not in ('true', 'false'):
                    invalid_bools.append(f'{key}={val}')
            if invalid_bools:
                add('env.booleans', 'env', '认证与白名单布尔配置', 'fail',
                    '布尔配置值非法（仅支持 true/false）: ' + '、'.join(invalid_bools),
                    '修正 .env 中对应项为 true 或 false，或使用 ./mcnet.sh mode / ./mcnet.sh whitelist 调整')
            elif empty_bools:
                add('env.booleans', 'env', '认证与白名单布尔配置', 'warn',
                    '未显式配置: ' + '、'.join(empty_bools) + '（将使用默认值）',
                    '运行 ./mcnet.sh init 补全默认布尔配置')
            else:
                add('env.booleans', 'env', '认证与白名单布尔配置', 'ok',
                    f"ONLINE_MODE={self.env['ONLINE_MODE']}，WHITE_LIST={self.env['WHITE_LIST']}")

            public_url = (self.env.get('MCSM_PUBLIC_URL') or '').strip()
            if public_url:
                parsed = urlparse(public_url)
                if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                    add('env.public_url', 'env', '面板公网地址', 'fail',
                        f'MCSM_PUBLIC_URL 格式无效: {public_url}',
                        '修改 .env 中的 MCSM_PUBLIC_URL 为 http:// 或 https:// 开头的有效地址，再执行 ./mcnet.sh up')
            if getattr(self, 'tz_error', None):
                add('env.timezone', 'env', '时区配置', 'fail',
                    f'TZ 配置无效: {self.tz_error}',
                    '将 .env 中的 TZ 留空以继承宿主机时区，或设置为合法 IANA 时区名（如 Asia/Shanghai）')

        # 2. Docker 网络检查
        network_name = self.env.get('MCNET_NETWORK') or 'mcnet'
        try:
            self.docker.request('GET', '/networks/' + quote(network_name, safe=''))
            add('network', 'network', 'Docker 网络', 'ok', f'Docker 网络 {network_name} 已就绪')
        except DockerError as error:
            if error.status == 404:
                add('network', 'network', 'Docker 网络', 'fail', f'Docker 网络 {network_name} 不存在',
                    '运行 ./mcnet.sh up 创建网络并启动服务')
            else:
                add('network', 'network', 'Docker 网络', 'fail', f'无法检查 Docker 网络 {network_name}: {error}',
                    '检查 Docker 服务状态与 /var/run/docker.sock 访问权限')

        # 3. 7 个服务容器运行与健康检查
        containers = {}
        for service in SERVICES:
            name = 'mcnet-' + service
            info = self.docker.inspect(name)
            containers[service] = info
            up_cmd = f'./mcnet.sh up {service}' if service in GAMES else './mcnet.sh up'
            if not info:
                add('container.' + service, 'containers', f'容器 {service}', 'fail',
                    f'{name} 容器不存在', f'运行 {up_cmd} 创建并启动服务')
                continue
            state = info.get('State') or {}
            status = state.get('Status', 'stopped')
            running = bool(state.get('Running'))
            raw_health = (state.get('Health') or {}).get('Status')
            health = raw_health if raw_health and raw_health != 'none' else None
            if not running:
                add('container.' + service, 'containers', f'容器 {service}', 'fail',
                    f'{name} 未运行（状态: {status}）', f'运行 {up_cmd} 启动服务')
            elif health == 'unhealthy':
                add('container.' + service, 'containers', f'容器 {service}', 'fail',
                    f'{name} 运行中但健康检查失败（unhealthy）',
                    f'运行 ./mcnet.sh logs {service} --no-follow 排查原因，必要时执行 ./mcnet.sh restart {service}')
            elif health == 'starting':
                add('container.' + service, 'containers', f'容器 {service}', 'warn',
                    f'{name} 正在启动中（starting）',
                    f'稍候片刻再执行 ./mcnet.sh ps 或 ./mcnet.sh logs {service} 查看启动进度')
            else:
                detail = f'{name} 运行中（{health}）' if health else f'{name} 运行中'
                add('container.' + service, 'containers', f'容器 {service}', 'ok', detail)

        # 4. mcsm-daemon 面板连接与数据目录一致性
        mismatch = getattr(self, 'data_path_mismatch', None)
        if mismatch:
            add('panel.data_path', 'panel', '面板数据目录', 'fail',
                f'mcsm-daemon 当前挂载数据目录为 {mismatch[0]}，与当前目录 {mismatch[1]} 不一致',
                f'请切换到原部署目录（对应 {mismatch[0]}）执行管理命令')

        daemon_info = containers.get('mcsm-daemon')
        if not daemon_info or not (daemon_info.get('State') or {}).get('Running'):
            add('panel.daemon', 'panel', 'MCSManager 面板连接', 'fail',
                'mcsm-daemon 未运行，无法连接面板守护进程',
                '运行 ./mcnet.sh up 启动管理面板')
        else:
            try:
                states = json.loads(self.control('status'))
                if len(states) < len(GAMES):
                    add('panel.daemon', 'panel', 'MCSManager 面板连接', 'warn',
                        f'mcsm-daemon 已连接，但仅发现 {len(states)}/{len(GAMES)} 个托管游戏实例',
                        '运行 ./mcnet.sh up 同步面板实例配置')
                else:
                    not_running_in_panel = [
                        s['service'] for s in states
                        if containers.get(s['service'])
                        and (containers[s['service']].get('State') or {}).get('Running')
                        and s.get('status') != 3
                    ]
                    if not_running_in_panel:
                        add('panel.daemon', 'panel', 'MCSManager 面板连接', 'warn',
                            'mcsm-daemon 已连接，但以下运行中容器面板状态未同步为运行中: ' + '、'.join(not_running_in_panel),
                            '稍候等待实例接管完成，或执行 ./mcnet.sh ps 确认状态')
                    else:
                        add('panel.daemon', 'panel', 'MCSManager 面板连接', 'ok',
                            f'mcsm-daemon 连接正常，已托管 {len(states)} 个游戏实例')
            except (DockerError, RuntimeError, ValueError) as error:
                add('panel.daemon', 'panel', 'MCSManager 面板连接', 'fail',
                    f'无法连接 mcsm-daemon 面板接口: {error}',
                    '运行 ./mcnet.sh logs mcsm-daemon --no-follow 排查错误，必要时执行 ./mcnet.sh restart mcsm-daemon')

        # 5. 镜像服联动凭据 data/mcnet-mirror/connection.json（宿主机路径 data/mcsm/web/data/mcnet-mirror/connection.json）
        mirror_conn = ROOT / 'data/mcsm/web/data/mcnet-mirror/connection.json'
        if not mirror_conn.exists():
            add('mirror.connection', 'mirror', '镜像服联动凭据', 'warn',
                '未找到镜像服联动凭据（data/mcsm/web/data/mcnet-mirror/connection.json）',
                '运行 ./mcnet.sh up 启动并初始化管理面板以生成联动凭据')
        else:
            try:
                conn_data = json.loads(mirror_conn.read_text(encoding='utf-8'))
                if not isinstance(conn_data, dict):
                    raise ValueError('JSON 根节点必须为对象')
                missing_fields = [k for k in ('url', 'uuid', 'remote_uuid', 'apikey') if not str(conn_data.get(k) or '').strip()]
                if missing_fields:
                    add('mirror.connection', 'mirror', '镜像服联动凭据', 'fail',
                        '镜像服联动凭据缺少关键字段: ' + '、'.join(missing_fields),
                        '运行 ./mcnet.sh restart mcsm-web 或 ./mcnet.sh up 重新生成联动凭据')
                elif conn_data.get('enable') is False:
                    add('mirror.connection', 'mirror', '镜像服联动凭据', 'warn',
                        '镜像服联动凭据已生成，但 enable 为 false',
                        '检查 data/mcsm/web/data/mcnet-mirror/connection.json 或执行 ./mcnet.sh restart mcsm-web')
                else:
                    add('mirror.connection', 'mirror', '镜像服联动凭据', 'ok',
                        '镜像服联动凭据已就绪（data/mcnet-mirror/connection.json）')
            except (OSError, ValueError) as error:
                add('mirror.connection', 'mirror', '镜像服联动凭据', 'fail',
                    f'镜像服联动凭据读取或解析失败: {error}',
                    '检查 data/mcsm/web/data/mcnet-mirror/connection.json 权限与内容，或执行 ./mcnet.sh restart mcsm-web')

        # 6. 共享白名单检查
        wl_raw = self.env.get('WHITE_LIST', '').strip().lower()
        om_raw = self.env.get('ONLINE_MODE', '').strip().lower()
        wl_enabled = (wl_raw == 'true') if wl_raw in ('true', 'false') else (om_raw != 'false')
        wl_path = ROOT / 'data/whitelist/whitelist.json'
        if not wl_path.exists():
            if wl_enabled:
                add('whitelist.file', 'whitelist', '共享白名单', 'warn',
                    'WHITE_LIST=true，但 data/whitelist/whitelist.json 尚未创建',
                    '运行 ./mcnet.sh whitelist add java <玩家名> 添加玩家，或执行 ./mcnet.sh whitelist sync 初始化')
            else:
                add('whitelist.file', 'whitelist', '共享白名单', 'ok',
                    'WHITE_LIST=false，未启用白名单（共享白名单文件尚未创建）')
        else:
            try:
                wl_data = json.loads(wl_path.read_text(encoding='utf-8'))
                if not isinstance(wl_data, list):
                    raise ValueError('JSON 根节点必须为数组')
                bad_entries = [
                    idx for idx, entry in enumerate(wl_data)
                    if not isinstance(entry, dict)
                    or not str(entry.get('uuid') or '').strip()
                    or not str(entry.get('name') or '').strip()
                ]
                if bad_entries:
                    add('whitelist.file', 'whitelist', '共享白名单', 'fail',
                        f'data/whitelist/whitelist.json 存在缺少 uuid/name 的异常条目（索引: {bad_entries[:5]}）',
                        '修复 data/whitelist/whitelist.json 后执行 ./mcnet.sh whitelist sync')
                elif wl_enabled and len(wl_data) == 0:
                    add('whitelist.file', 'whitelist', '共享白名单', 'warn',
                        'WHITE_LIST=true，但共享白名单为空（0 名玩家），普通玩家将无法进入',
                        '运行 ./mcnet.sh whitelist add java <玩家名> 添加玩家，或执行 ./mcnet.sh whitelist off 关闭白名单')
                elif not wl_enabled and len(wl_data) > 0:
                    add('whitelist.file', 'whitelist', '共享白名单', 'ok',
                        f'共享白名单 JSON 合法（{len(wl_data)} 名玩家），当前 WHITE_LIST=false 未启用（如需启用可执行 ./mcnet.sh whitelist on）')
                else:
                    state_note = 'WHITE_LIST=true 已启用' if wl_enabled else 'WHITE_LIST=false'
                    add('whitelist.file', 'whitelist', '共享白名单', 'ok',
                        f'共享白名单 JSON 合法（{len(wl_data)} 名玩家），{state_note}')
            except (OSError, ValueError) as error:
                add('whitelist.file', 'whitelist', '共享白名单', 'fail',
                    f'data/whitelist/whitelist.json 解析失败: {error}',
                    '修复或重建 data/whitelist/whitelist.json 后执行 ./mcnet.sh whitelist sync')

        summary = {
            'ok': sum(1 for c in checks if c['status'] == 'ok'),
            'warn': sum(1 for c in checks if c['status'] == 'warn'),
            'fail': sum(1 for c in checks if c['status'] == 'fail'),
            'total': len(checks),
        }
        overall = 'fail' if summary['fail'] else ('warn' if summary['warn'] else 'ok')
        if as_json:
            print(json.dumps({'status': overall, 'summary': summary, 'checks': checks}, ensure_ascii=False, indent=2))
        else:
            tags = {'ok': '[OK]  ', 'warn': '[WARN]', 'fail': '[FAIL]'}
            for check in checks:
                print(f"{tags[check['status']]} {check['name']}: {check['message']}")
                if check['hint']:
                    print(f"       建议: {check['hint']}")
            print(f"汇总: 通过 {summary['ok']} 项，警告 {summary['warn']} 项，失败 {summary['fail']} 项")
        return 1 if summary['fail'] else 0

    def run(self, command, args):
        if command in ('mode', 'whitelist'):
            self.runtime([command, *args])
            if command == 'mode' and args != ['status']:
                self.__init__(self.docker)
                self.up(GAMES)
            elif command == 'whitelist' and args and args[0] in ('on', 'off'):
                daemon = self.docker.inspect('mcnet-mcsm-daemon')
                if daemon and daemon.get('State', {}).get('Running'):
                    self.control('sync')
                else:
                    print('mcsm-daemon: 未运行，已跳过面板同步；下次启动时自动应用')
            return
        if command == 'ps':
            as_json = False
            selected = []
            for arg in args:
                if arg == '--json':
                    as_json = True
                elif arg.startswith('-'):
                    raise ValueError(f'未知选项: {arg}')
                elif arg not in SERVICES:
                    raise ValueError(f'未知服务: {arg}')
                elif arg not in selected:
                    selected.append(arg)
            self.status(selected or SERVICES, as_json=as_json)
            return
        if command == 'rcon':
            self.rcon(args)
            return
        if command == 'versions':
            self.versions(args)
            return
        if command == 'doctor':
            return self.doctor(args)
        if any(s not in SERVICES for s in args): raise ValueError('未知服务')
        games = list(dict.fromkeys(s for s in (args or GAMES) if s in GAMES))
        if command in ('up', 'update'): self.up(games, pull=command == 'update')
        elif command == 'restart':
            if games:
                self.require_daemon(games)
            for service in games: self.stop_game(service); self.start_game(service)
            for service in dict.fromkeys(s for s in args if s in (*PANELS, 'gateway')):
                self.docker.request('POST', '/containers/' + quote('mcnet-' + service, safe='') + '/restart?t=30')
            self.status()
        elif command == 'down':
            order = (*reversed(GAMES), 'gateway', 'mcsm-web', 'mcsm-daemon')
            targets = [s for s in order if s in set(args)] if args else list(order)
            for service in targets:
                self.docker.stop('mcnet-' + service)
        else: raise ValueError('未知命令: ' + command)


if __name__ == '__main__':
    try:
        if len(sys.argv) < 2:
            raise ValueError('缺少命令')
        command = sys.argv[1]
        code = Manager(require_env=command not in ('doctor', 'versions', 'rcon')).run(command, sys.argv[2:])
        if isinstance(code, int) and code:
            sys.exit(code)
    except (DockerError, RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print('[error] ' + str(error), file=sys.stderr)
        sys.exit(1)
