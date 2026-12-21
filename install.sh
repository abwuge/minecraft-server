#!/usr/bin/env bash
# 安装或更新 MCSManager 管理的 Minecraft 群组服。
set -euo pipefail
INSTALL_DIR="${1:-.}"
for tool in docker curl python3; do
  command -v "$tool" >/dev/null || { echo "[error] 未找到 $tool" >&2; exit 1; }
done
mkdir -p "$INSTALL_DIR"
cd "$INSTALL_DIR"
revision=$(curl -fsSL https://api.github.com/repos/abwuge/minecraft-server/commits/main | python3 -c 'import json,re,sys; sha=str(json.load(sys.stdin).get("sha","")); sys.exit("[error] 无效的提交哈希") if not re.fullmatch(r"[0-9a-fA-F]{40}", sha) else print(sha)')
[[ "$revision" =~ ^[0-9a-fA-F]{40}$ ]] || { echo "[error] 无效的提交哈希: $revision" >&2; exit 1; }
source_url="https://raw.githubusercontent.com/abwuge/minecraft-server/$revision"
stage=$(mktemp -d "${PWD}/.mcnet-install.XXXXXX")
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/config/gateway"
for file in .env.example mcnet.sh mcnet.py config/gateway/Caddyfile; do
  curl -fsSL "$source_url/$file" -o "$stage/$file"
done
chmod +x "$stage/mcnet.sh"
mkdir -p config/gateway
for file in .env.example mcnet.sh mcnet.py; do
  mv -f "$stage/$file" "$file"
done
if [ -e config/gateway/Caddyfile ]; then
  mv -f "$stage/config/gateway/Caddyfile" config/gateway/Caddyfile.example
else
  mv -f "$stage/config/gateway/Caddyfile" config/gateway/Caddyfile
fi
rm -rf "$stage"
trap - EXIT
MCNET_SKIP_REFRESH=1 ./mcnet.sh update
printf '[install] 已就绪: %s\n' "$PWD"
