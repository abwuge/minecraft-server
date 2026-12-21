#!/usr/bin/env bash
# Minecraft 群组服管理脚本 (Linux / macOS / WSL2)
set -euo pipefail
cd "$(dirname "$0")"
CMD="${1:-help}"
[ "$#" -eq 0 ] || shift

_init() {
  (
    umask 077
    python3 - <<'PY'
from pathlib import Path
import fcntl, os, re, secrets, socket, tempfile
p = Path('.env')
existed = p.exists()
original = p.read_text() if existed else None
s = original if existed else Path('.env.example').read_text()
def get(key):
    m = re.search(r'(?m)^' + key + r'=(.*)$', s)
    return m.group(1).strip() if m else ''
def put(key, value):
    global s
    pattern = r'(?m)^' + key + r'=.*$'
    if re.search(pattern, s):
        s = re.sub(pattern, lambda _: key + '=' + value, s)
    else:
        s = s.rstrip() + '\n' + key + '=' + value + '\n'
for key, placeholder, length in [('VELOCITY_FORWARDING_SECRET', 'change-me-to-random-hex', 24), ('RCON_PASSWORD', 'change-me-rcon', 16)]:
    if get(key) in ('', placeholder): put(key, secrets.token_hex(length))
if not get('ONLINE_MODE'): put('ONLINE_MODE', 'true')
if not get('WHITE_LIST'): put('WHITE_LIST', get('ONLINE_MODE'))
if not get('MCSM_NODE_ADDRESS') and not get('MCSM_PUBLIC_URL'):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(('8.8.8.8', 80))
            address = sock.getsockname()[0]
        except OSError:
            address = '127.0.0.1'
    put('MCSM_NODE_ADDRESS', address)
if not existed:
    fd, tmp_name = tempfile.mkstemp(prefix='.env.', suffix='.tmp', dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            fd = -1
            handle.write(s)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(0o600)
        os.replace(tmp, p)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
elif s != original:
    data = s.encode('utf-8')
    fd = os.open(p, os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fchmod(fd, 0o600)
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(data)
        written = 0
        while written < len(data):
            written += os.write(fd, view[written:])
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    finally:
        os.close(fd)
elif (p.stat().st_mode & 0o777) != 0o600:
    p.chmod(0o600)
print('[init] 配置已就绪')
PY
  )
}

_image() {
  python3 - <<'PYIMAGE'
from pathlib import Path
values = {}
for line in Path('.env').read_text().splitlines():
    s = line.strip()
    if s and not s.startswith('#') and '=' in s:
        k, v = s.split('=', 1)
        values[k.strip()] = v.strip()
print(values.get('IMAGE_PROXY') or f"ghcr.io/{values.get('GHCR_OWNER') or 'abwuge'}/mc-proxy:{values.get('IMAGE_TAG') or 'latest'}")
PYIMAGE
}
_timezone() {
  python3 - <<'PYTZ'
from pathlib import Path
import os
zone = os.environ.get('TZ', '').lstrip(':')
if not zone:
    local = str(Path('/etc/localtime').resolve())
    if '/zoneinfo/' in local:
        zone = local.split('/zoneinfo/', 1)[1]
    elif Path('/etc/timezone').is_file():
        zone = Path('/etc/timezone').read_text().strip()
    elif Path('/etc/localtime').is_file():
        content = Path('/etc/localtime').read_bytes()
        table = Path('/usr/share/zoneinfo/zone1970.tab')
        keys = ['Etc/UTC'] + ([l.split('\t')[2] for l in table.read_text().splitlines() if l and not l.startswith('#')] if table.exists() else [])
        zone = next((key for key in keys if (Path('/usr/share/zoneinfo') / key).is_file() and (Path('/usr/share/zoneinfo') / key).read_bytes() == content), '')
print(zone or 'Etc/UTC')
PYTZ
}
_network() {
  python3 - <<'PYNET'
from pathlib import Path
values = {}
for line in Path('.env').read_text().splitlines():
    s = line.strip()
    if s and not s.startswith('#') and '=' in s:
        k, v = s.split('=', 1)
        values[k.strip()] = v.strip()
print(values.get('MCNET_NETWORK') or 'mcnet')
PYNET
}
_manager() {
  _init
  local network
  network="$(_network)"
  docker network inspect "$network" >/dev/null 2>&1 || docker network create "$network" >/dev/null
  if [ "$1" = update ]; then docker pull "$(_image)"; fi
  docker run --rm --network "$network" --env-file .env \
    -e "MCNET_HOST_TIMEZONE=$(_timezone)" \
    -v "$PWD:/mcnet-host" -v "$PWD/data/whitelist:/whitelist" \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --entrypoint python3 "$(_image)" /mcnet-host/mcnet.py "$@"
}
_MCNET_REFRESH_STAGE=""
_cleanup_refresh() {
  local dir="${_MCNET_REFRESH_STAGE:-}"
  _MCNET_REFRESH_STAGE=""
  if [ -n "$dir" ]; then
    rm -rf "$dir"
  fi
}
_refresh() {
  local revision source_url stage f status=0
  local prev_exit prev_int prev_term
  revision=$(curl -fsSL https://api.github.com/repos/abwuge/minecraft-server/commits/main | python3 -c 'import json,re,sys; sha=str(json.load(sys.stdin).get("sha","")); sys.exit("[error] 无效的提交哈希") if not re.fullmatch(r"[0-9a-fA-F]{40}", sha) else print(sha)')
  [[ "$revision" =~ ^[0-9a-fA-F]{40}$ ]] || { echo "[error] 无效的提交哈希: $revision" >&2; exit 1; }
  source_url="https://raw.githubusercontent.com/abwuge/minecraft-server/$revision"
  prev_exit=$(trap -p EXIT)
  prev_int=$(trap -p INT)
  prev_term=$(trap -p TERM)
  stage=$(mktemp -d "${PWD}/.mcnet-refresh.XXXXXX")
  _MCNET_REFRESH_STAGE="$stage"
  trap '_cleanup_refresh' EXIT
  trap '_cleanup_refresh; trap - INT; kill -INT $$' INT
  trap '_cleanup_refresh; trap - TERM; kill -TERM $$' TERM
  _refresh_stage() {
    mkdir -p "$stage/config/gateway" || return $?
    for f in .env.example mcnet.py mcnet.sh config/gateway/Caddyfile; do
      curl -fsSL "$source_url/$f" -o "$stage/$f" || return $?
    done
    chmod +x "$stage/mcnet.sh" || return $?
    mkdir -p config/gateway || return $?
    for f in .env.example mcnet.py mcnet.sh; do
      mv -f "$stage/$f" "$f" || return $?
    done
    if [ -e config/gateway/Caddyfile ]; then
      mv -f "$stage/config/gateway/Caddyfile" config/gateway/Caddyfile.example || return $?
    else
      mv -f "$stage/config/gateway/Caddyfile" config/gateway/Caddyfile || return $?
    fi
  }
  _refresh_stage || status=$?
  unset -f _refresh_stage
  _cleanup_refresh
  eval "${prev_exit:-trap - EXIT}"
  eval "${prev_int:-trap - INT}"
  eval "${prev_term:-trap - TERM}"
  return "$status"
}
case "$CMD" in
  help)
    cat <<'EOF'
用法: ./mcnet.sh 命令 [子命令]
  init                     初始化 .env
  up [服务]                应用配置并通过 MCSManager 启动容器
  down [服务]              停止指定或全部服务，保留数据
  restart [服务]           重启服务
  ps                       查看容器和面板状态
  logs [服务]              跟随日志，默认 proxy
  console 服务             进入控制台；Ctrl+P、Ctrl+Q 退出
  mode online|offline|status
  whitelist list|add|remove|on|off|sync
  update [服务]            下载脚本和镜像并更新；原安装命令也可更新
  clean-data               删除全部游戏与面板数据（需输入 YES）
服务: proxy、main、mirror、create、mcsm-web、mcsm-daemon、gateway
EOF
    ;;
  init) _init ;;
  up|down|restart|ps|mode|whitelist) _manager "$CMD" "$@" ;;
  update)
    if [ "${MCNET_SKIP_REFRESH:-0}" != 1 ]; then
      _refresh
      MCNET_SKIP_REFRESH=1 exec bash ./mcnet.sh update "$@"
    fi
    _manager update "$@"
    ;;
  logs) docker logs -f --tail=200 "mcnet-${1:-proxy}" ;;
  console)
    [ "$#" -eq 1 ] || { echo '用法: console 服务' >&2; exit 1; }
    docker attach "mcnet-$1" ;;
  clean-data)
    read -r -p '确认删除全部 data/？输入 YES: ' ans
    [ "$ans" = YES ] || exit 1
    if [ -f .env ]; then _manager down; fi
    rm -rf data/ ;;
  *) echo "[error] 未知命令: $CMD；运行 ./mcnet.sh help 查看帮助" >&2; exit 1 ;;
esac
