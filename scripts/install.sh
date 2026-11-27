#!/bin/sh
# Install or repair the usage controller for the current user (no sudo).
# Idempotent: runs the tests, links the CLI, installs the user units with this
# checkout's paths and enables them. Settings: ~/.config/cliproxy-usage/env
# (see README). An executable local/install-hook.sh, if present, runs before
# the units change (for a setup's own schedule registry or monitoring).
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
UNITS="$HOME/.config/systemd/user"
SETTINGS=${CLIPROXY_USAGE_ENV:-$HOME/.config/cliproxy-usage/env}

python3 -m unittest discover -s "$ROOT/tests" -t "$ROOT" >/dev/null 2>&1 || {
    echo "unit tests failed; run: python3 -m unittest discover -s tests -t ." >&2; exit 1; }

setting() {  # setting NAME DEFAULT: environment, else settings file, else default
    eval "value=\${$1:-}"
    if [ -z "$value" ] && [ -f "$SETTINGS" ]; then
        value=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$SETTINGS" | tail -n 1 | tr -d "\"'")
    fi
    printf '%s' "${value:-$2}"
}
CLIPROXY_DIR=$(setting CLIPROXY_DIR /srv/docker/cliproxy)
# Times: the page shows each viewer's own zone; the CLI, journal and phone
# notifications use CLIPROXY_TIMEZONE, else TZ, else the system's zone, else UTC.
ZONE=$(CLIPROXY_TIMEZONE=$(setting CLIPROXY_TIMEZONE '') python3 -I -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from usage_controller import localtime; print(localtime.LOCAL.key)' "$ROOT")
echo "time zone: $ZONE (detected; the Usage routing page uses each viewer's browser zone)"
if [ "$ZONE" = UTC ]; then
    echo "note: if you are not on UTC, set CLIPROXY_TIMEZONE (e.g. Europe/Berlin) in $SETTINGS" >&2
fi
[ -d "$CLIPROXY_DIR" ] || { echo "CLIPROXY_DIR $CLIPROXY_DIR does not exist; set it in $SETTINGS" >&2; exit 1; }

if [ -x "$ROOT/local/install-hook.sh" ]; then
    "$ROOT/local/install-hook.sh"
fi

mkdir -p "$HOME/.local/bin" "$UNITS"
ln -sfn "$ROOT/bin/cliproxy-usage" "$HOME/.local/bin/cliproxy-usage"
for unit in "$ROOT"/systemd/*; do
    sed -e "s#@ROOT@#$ROOT#g" -e "s#@CLIPROXY_DIR@#$CLIPROXY_DIR#g" "$unit" > "$UNITS/$(basename "$unit").tmp"
    chmod 0644 "$UNITS/$(basename "$unit").tmp"
    mv "$UNITS/$(basename "$unit").tmp" "$UNITS/$(basename "$unit")"
done
systemctl --user daemon-reload
if [ -f "$HOME/.config/cliproxy-usage/t3-quota.env" ]; then
    systemctl --user enable cliproxy-t3-quota.service
    systemctl --user restart cliproxy-t3-quota.service
else
    systemctl --user disable --now cliproxy-t3-quota.service 2>/dev/null || true
fi
systemctl --user enable --now cliproxy-usage.timer
systemctl --user restart cliproxy-usage.timer
systemctl --user enable cliproxy-usage.path
systemctl --user restart cliproxy-usage.path
# MCP endpoint for agents: only when CLIPROXY_MCP=1 (see README, "MCP server").
if [ "$(setting CLIPROXY_MCP 0)" = 1 ]; then
    systemctl --user enable cliproxy-usage-mcp.service
    systemctl --user restart cliproxy-usage-mcp.service
else
    systemctl --user disable --now cliproxy-usage-mcp.service 2>/dev/null || true
fi
# Home Assistant mirror: only once its broker is configured (see README).
if [ -n "$(setting CLIPROXY_MQTT_HOST '')" ]; then
    systemctl --user enable cliproxy-usage-ha.path
    systemctl --user restart cliproxy-usage-ha.path
    systemctl --user enable cliproxy-usage-ha-listen.service
    systemctl --user restart cliproxy-usage-ha-listen.service
else
    echo "cliproxy-usage-ha.path left disabled: CLIPROXY_MQTT_HOST is not set" >&2
fi
systemctl --user list-timers cliproxy-usage.timer --no-pager
