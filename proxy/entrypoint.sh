#!/usr/bin/env bash
set -euo pipefail
DATA_DIR="${MCNET_DATA_DIR:-/data}"
OPT_PROXY_DIR="${MCNET_OPT_PROXY_DIR:-/opt/proxy}"
TPL_DIR="$OPT_PROXY_DIR/templates"
RUNTIME_PY="${MCNET_RUNTIME_PY:-/opt/mcnet/runtime.py}"

ensure_symlink() {
  local target="$1" link="$2"
  if [ -e "$link" ]; then
    return 0
  fi
  if [ -L "$link" ]; then
    rm -f "$link"
  fi
  ln -s "$target" "$link"
}

cd "$DATA_DIR"

# Symlink baked plugins into the runtime plugins/ folder so Velocity loads
# them from the read-only image layer (zero copy, survives volume reset).
# User-supplied jars dropped directly into /data/plugins/ are kept as-is.
mkdir -p "$DATA_DIR/plugins"
shopt -s nullglob
for link in "$DATA_DIR/plugins"/*.jar; do
  if [ -L "$link" ] && [[ $(readlink "$link") == "$OPT_PROXY_DIR"/plugins/* ]]; then
    rm "$link"
  fi
done
for jar in "$OPT_PROXY_DIR"/plugins/*.jar; do
  base=$(basename "$jar")
  link="$DATA_DIR/plugins/$base"
  ensure_symlink "$jar" "$link"
done
shopt -u nullglob

# 渲染 velocity.toml (仅首次; 文件存在则保留用户修改)
if [ ! -f "$DATA_DIR/velocity.toml" ]; then
  envsubst < "$TPL_DIR/velocity.toml.tmpl" > "$DATA_DIR/velocity.toml"
fi

# 写 forwarding.secret 文件 (Velocity 默认从此文件读)
(
  umask 077
  tmp="$DATA_DIR/.forwarding.secret.tmp.$$"
  printf '%s' "${VELOCITY_FORWARDING_SECRET}" > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$DATA_DIR/forwarding.secret"
)

python3 "$RUNTIME_PY" prepare-proxy

exec java -Xms${XMS:-512M} -Xmx${XMX:-1G} \
  -XX:+UseG1GC -XX:G1HeapRegionSize=4M -XX:+UnlockExperimentalVMOptions \
  -XX:+ParallelRefProcEnabled -XX:+AlwaysPreTouch \
  -jar /opt/velocity.jar
