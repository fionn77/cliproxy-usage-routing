#!/bin/bash
# Follow the README on a machine that has nothing but Docker and Python, with a
# real proxy, and check that the page and usage.json come up. For CI: it
# installs user units and a proxy container, so never run it on a machine that
# already uses either.
set -euo pipefail
[ "${CI:-}" = true ] || { echo "only for a throwaway CI machine" >&2; exit 1; }
ROOT=$(cd "$(dirname "$0")/.." && pwd)
export CLIPROXY_DIR=$HOME/cliproxy XDG_RUNTIME_DIR=/run/user/$(id -u)
sudo loginctl enable-linger "$(id -un)"
for _ in $(seq 30); do [ -S "$XDG_RUNTIME_DIR/bus" ] && break; sleep 1; done
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus

mkdir -p "$CLIPROXY_DIR"/{plugins,usage-status,auths} ~/.config/cliproxy-usage
KEY=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
cat > "$CLIPROXY_DIR/config.yaml" <<YAML
plugins:
  enabled: true
YAML
(umask 077; printf '%s\n' "$KEY" > ~/.config/cliproxy-usage/management-key
 printf 'CLIPROXY_DIR=%s\nCLIPROXY_MANAGEMENT_KEY_FILE=%s\n' "$CLIPROXY_DIR" "$HOME/.config/cliproxy-usage/management-key" \
     > ~/.config/cliproxy-usage/env)

"$ROOT/plugin/usage-routing/build.sh" --install
MANAGEMENT_PASSWORD=$KEY docker run -d --name cliproxy --network host -e MANAGEMENT_PASSWORD \
    -v "$CLIPROXY_DIR/config.yaml:/CLIProxyAPI/config.yaml" -v "$CLIPROXY_DIR/auths:/root/.cli-proxy-api" \
    -v "$CLIPROXY_DIR/plugins:/CLIProxyAPI/plugins:ro" -v "$CLIPROXY_DIR/usage-status:/CLIProxyAPI/usage-status:ro" \
    "$PROXY_IMAGE" >/dev/null
trap 'docker logs cliproxy 2>&1 | tail -40; journalctl --user -u "cliproxy-usage*" --no-pager | tail -40' ERR
BASE=http://127.0.0.1:8317/v0/resource/plugins/usage-routing
ready() { for _ in $(seq 30); do curl -fsS "$BASE/usage.json" 2>/dev/null && return; sleep 1; done; return 1; }

echo "== before the controller has run"
ready | tee /dev/stderr | grep -q 'No status yet'

"$ROOT/scripts/install.sh"
~/.local/bin/cliproxy-usage run
~/.local/bin/cliproxy-usage dashboard-init
docker restart cliproxy >/dev/null
echo "== after"
ready | tee /dev/stderr | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["schema"] == 1 and not d["problem"] and not d["stale"], d'
curl -fsS "$BASE/status" | grep -q 'Usage routing'
systemctl --user is-active cliproxy-usage.timer cliproxy-usage.path
systemctl --user start cliproxy-usage.service
echo "fresh install works"
