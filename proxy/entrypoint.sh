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

escape_toml_string() {
  python3 -c 'import os, sys; s = os.environ.get(sys.argv[1], ""); sys.stdout.write(s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t"))' "$1"
}

render_template() {
  local tpl="$1" out="$2" vars="$3" mode="${4:-}"
  local dir base tmp
  dir=$(dirname "$out")
  base=$(basename "$out")
  tmp="$dir/.${base}.tmp.$$"
  (
    trap 'rm -f "$tmp"' EXIT
    if [ "$mode" = "600" ]; then
      umask 077
    fi
    envsubst "$vars" < "$tpl" > "$tmp"
    if [ "$mode" = "600" ]; then
      chmod 600 "$tmp"
    fi
    mv -f "$tmp" "$out"
  )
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
  (
    escaped_motd=$(escape_toml_string MOTD_PROXY)
    export MOTD_PROXY="$escaped_motd"
    render_template "$TPL_DIR/velocity.toml.tmpl" "$DATA_DIR/velocity.toml" '${MOTD_PROXY}'
  )
fi

# 写 forwarding.secret 文件 (Velocity 默认从此文件读)
(
  umask 077
  tmp="$DATA_DIR/.forwarding.secret.tmp.$$"
  trap 'rm -f "$tmp"' EXIT
  printf '%s' "${VELOCITY_FORWARDING_SECRET}" > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$DATA_DIR/forwarding.secret"
)

python3 "$RUNTIME_PY" prepare-proxy

exec java -Xms${XMS:-512M} -Xmx${XMX:-1G} \
  -XX:+UseG1GC -XX:G1HeapRegionSize=4M -XX:+UnlockExperimentalVMOptions \
  -XX:+ParallelRefProcEnabled -XX:+AlwaysPreTouch \
  -jar /opt/velocity.jar
