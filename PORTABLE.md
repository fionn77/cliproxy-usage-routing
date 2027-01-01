# cliproxy-usage-routing: portability record

What anyone needs to install usage-aware account routing for CLIProxyAPI on
their own machine. Keep this current: every change that adds a requirement,
bakes in a setup-specific value or changes how secrets are handled gets a line
here and in the change log below, in the same step.

This file records the **current** state. "(unverified)" marks items not
confirmed on a fresh install.

## 1. Platform

- Linux with systemd user units (the controller runs as the owner, no root).
  Verified on Ubuntu 24.04 amd64; others (unverified).
- CLIProxyAPI v8 with the native plugin host (schema version: `schemaVersion`
  in `plugin/usage-routing/main.go`) running in Docker, with `plugins.enabled: true`, its Management API
  reachable on loopback and the management key known.
- The proxy's data directory (`CLIPROXY_DIR`, default `/srv/docker/cliproxy`)
  must be readable by the owner: `cliproxy-usage.path` watches it for
  settings saves.

## 2. System packages

- `python3` 3.11+ (stdlib only for the controller).
- Optional Home Assistant widget image: Pillow (`python3-pil`) and DejaVu
  fonts (`fonts-dejavu-core`, paths in `home_assistant.py`). Without them the
  image entity is left out and everything else works.
- Optional `scripts/setup-home-assistant.py`: `python3-requests`,
  `python3-websocket`.
- Plugin build: Docker with the `golang:1.24-bookworm` image
  (`build.sh` pulls it when missing). The plugin targets the proxy image's
  glibc (Debian bookworm, linux/amd64).

## 3. Proxy-side changes

- `CLIPROXY_DIR/plugins` and `CLIPROXY_DIR/usage-status` (0755), mounted
  read-only into the container at `/CLIProxyAPI/plugins` and
  `/CLIProxyAPI/usage-status` (the plugin reads
  `/CLIProxyAPI/usage-status/status.json`, `statusPath` in `main.go`).
- `plugins.enabled: true`; the plugin's settings live in
  `plugins.configs.usage-routing`.
- The controller writes auth-file `priority` and `disabled` through the
  Management API and, only while Conversation hold is on,
  `routing.session-affinity-ttl` (v8 config API); nothing else.

## 4. Users, files and state

- Settings: `~/.config/cliproxy-usage/env` (`CLIPROXY_USAGE_ENV`), KEY=value,
  no secrets.
- Policy: `~/.config/cliproxy-usage/policy.json` (`CLIPROXY_USAGE_POLICY`):
  aliases (auth file names, which contain e-mail addresses), limits, order.
- State: `~/.local/state/cliproxy-usage/` (`CLIPROXY_USAGE_STATE`):
  `state.json` (including `auth_disabled`: per-account access-loss reason/time), `home-assistant.json`, `reset-watch.json` (reset watch: public posts, source health), `agent-changes.jsonl` (MCP changes waiting for their phone notice; `CLIPROXY_AGENT_CHANGES` overrides), locks.
- Status page data: `CLIPROXY_DIR/usage-status/status.json`
  (`CLIPROXY_USAGE_STATUS`), readable by anyone who can reach the proxy port.

## 5. systemd user units

`scripts/install.sh` installs them with `@ROOT@` (the checkout) and
`@CLIPROXY_DIR@` filled in:

- `cliproxy-usage.timer` → `cliproxy-usage.service` every 15 seconds.
- `cliproxy-usage.path` → `cliproxy-usage-settings.service` on a settings save.
- `cliproxy-usage-ha.path` → `cliproxy-usage-ha.service` on a status write
  (enabled only when `CLIPROXY_MQTT_HOST` is set).
- `cliproxy-usage-mcp.service`: the MCP endpoint (enabled only when
  `CLIPROXY_MCP=1`); needs the management key like the controller.

## 6. Secrets

- `CLIPROXY_MANAGEMENT_KEY` (Management API) and, for Home Assistant,
  `CLIPROXY_MQTT_PASSWORD` (a broker-only login). Never in arguments, output,
  files in the checkout or logs.
- With [agent-secret] installed (`agent-secret exec NAME --env VAR -- cmd`,
  values in `~/.secrets/NAME`, mode 0600), `bin/cliproxy-usage` injects them
  from `cliproxy/management-key` and `cliproxy/mqtt-password` (override with
  `CLIPROXY_MANAGEMENT_KEY_SECRET` / `CLIPROXY_MQTT_PASSWORD_SECRET`).
- Without it: `CLIPROXY_MANAGEMENT_KEY_FILE` and `CLIPROXY_MQTT_PASSWORD_FILE`
  in the settings file name files that only the owner may read (refused
  otherwise).
- `scripts/setup-home-assistant.py` needs a temporary HA admin token in
  `HASS_TOKEN` and generates the broker password into
  `CLIPROXY_MQTT_PASSWORD_FILE` (default `~/.secrets/cliproxy/mqtt-password`).

[agent-secret]: not yet published; any tool that injects an environment variable works.

## 7. External accounts (roles only, never values)

- Provider subscriptions signed into CLIProxyAPI (Claude, Codex). Usage is read
  through the proxy's `api-call` with the stored credential.
- Optional: Home Assistant with an MQTT broker, the Companion app for
  notifications and widgets.

- Optional reset watch (off by default): unauthenticated HTTPS GETs to the
  community trackers listed in the policy (`rules.reset_watch.sources`, e.g.
  codex-reset.com, clauderesets.com) every few minutes. No account, key or
  personal data is sent; the User-Agent names this project.

## 8. Settings (formerly setup-specific values)

| Setting | Default | Used by |
|---|---|---|
| `CLIPROXY_DIR` | `/srv/docker/cliproxy` | status path, path unit, plugin install |
| `CLIPROXY_MANAGEMENT_URL` | `http://127.0.0.1:8317/v8/management` | controller |
| `CLIPROXY_DEFER_UNITS` | none | units that restart the proxy; runs wait |
| `CLIPROXY_TIMEZONE` | `TZ`, else the system zone, else UTC (`install.sh` prints it) | CLI, journal, notifications; the page uses the viewer's browser zone |
| `CLIPROXY_STATUS_URL` | none | HA card link, notification tap target, discovery origin |
| `CLIPROXY_MQTT_HOST` / `_PORT` / `_USER` | none / 1883 / `cliproxy-usage` | HA mirror |
| `HASS_URL` | `http://127.0.0.1:8123` | HA setup script |
| `CLIPROXY_MCP` | `0` | `install.sh` enables `cliproxy-usage-mcp.service` when `1` |
| `CLIPROXY_MCP_HOST` / `_PORT` | `127.0.0.1` / `8318` | MCP endpoint (publish it yourself, e.g. Tailscale Serve) |
| `CLIPROXY_LIMITS_URL` | none (read-only) | where other programs may set limits through that endpoint, a path on the proxy's address or a web address; published in `usage.json` |

Setup hooks (schedule registries, monitoring) go in an untracked
`local/install-hook.sh`.

## 9. Install and update

README "Install". Update: `git pull`, `scripts/install.sh`, and when the
plugin changed `plugin/usage-routing/build.sh --install` and a proxy restart.

## 10. Known gaps for a public package

- The plugin targets one proxy plugin ABI (C shared library built
  for the proxy image's glibc). Upstream changes break it until rebuilt.
- Only Claude and Codex usage parsers; Claude's usage endpoint rate-limits
  live checks (5-minute spacing).
- The status page is unauthenticated (proxy behaviour); it shows aliases and
  numbers only.
- The plugin is released for the plugin store; the controller is installed from
  a checkout only.
- The plugin reads `/CLIProxyAPI/usage-status/status.json`, so the proxy must
  run in its official container.
- Pillow, font paths and the HA setup script's dependencies are not checked
  by `install.sh`.

## Change log (portability-relevant)

- 2026-12-19: Plugin 1.26.0 adds an optional T3 Code hub for timed Claude
  pauses when no account is known to be ready. Requires a T3 version that pools CLIProxyAPI
  hubs by origin and an existing trusted management-key store. Add the
  same-origin base path `/v0/management/plugins/usage-routing/t3` as a
  second hub. Its authenticated `GET .../v0/management/auth-files` and
  `POST .../v0/management/api-call` use the existing status file. Rebuild
  the plugin and restart the proxy to load the routes.

- 2026-11-23: Optional MCP endpoint (`cliproxy-usage mcp`,
  `cliproxy-usage-mcp.service`, settings `CLIPROXY_MCP`, `CLIPROXY_MCP_HOST`,
  `CLIPROXY_MCP_PORT`), stdlib only, loopback by default and without its own
  login: publishing it is the setup's choice. New dashboard fields
  `only_<provider>[_until]` (Use only, plugin 1.23.0) and per-window
  `_pace_pct` / `_pace_until` (plugin 1.22.0).

- 2026-11-19: Limit reply also for real exhaustion (plugin 1.20.0): a window at
  100% used with the proxy's cooldown set counts as held back. Accounts with
  paid extra usage or credits beyond the plan would still be cooled by the
  proxy only after a real refusal, so the rule holds there too.

- 2026-11-19: Limit reply (plugin 1.19.0). The plugin declares the CLIProxyAPI
  v8 `request_interceptor` capability with `request_interceptor_omit_body_*`
  (checked against v8.0.69) and answers with a provider-style 429 while the
  status file's `providers[].limit_block` is set. The model-to-provider match
  (`claude*`, `gpt*`, `*codex*`, `o<digit>*`) is built in; a proxy that pools
  other providers for those model names would need it made a setting. The live
  service (`cliproxy-usage-live.service`) keeps controller code in memory:
  restart it after updating the checkout.

- 2026-11-28: On/off switch on every account card (plugin 1.25.0) and
  `disable-account`. Plugin config gains the one-shot
  `disable_account_request`; outcomes share `enable_results`. No new setting,
  dependency or timer. The live service needs a restart to pick up the
  controller change.

- 2026-11-19: Enable for turned-off accounts (page button, `enable-account`),
  with an immediate access check. The signed-out card links to the Management
  Center's `/management.html#/oauth` page (same origin as the plugin page); a
  dashboard that moves that route needs the link updated in `page.go`. State
  adds `enable_results` and `access_ok`; plugin config gains the one-shot
  `enable_account_request`. No new setting, dependency or timer.

- 2026-11-13: Automatic access-loss disabling uses existing native auth metadata
  and usage checks, with the controller master switch. No new dependency,
  endpoint, timer or plugin binary. State adds `auth_disabled` and sanitized
  usage-failure evidence; reports add `auth_actions`. Quota holds still recover
  automatically; access-loss holds require restored access and explicit enabling.

- 2026-10-17: Extracted from a private setup repository. Setup values became
  settings (`CLIPROXY_DIR`, `CLIPROXY_DEFER_UNITS`, `CLIPROXY_TIMEZONE`,
  `CLIPROXY_STATUS_URL`, MQTT host); units are templated by `install.sh`;
  secrets are injected by `bin/cliproxy-usage` instead of hard-coded
  agent-secret unit lines; schedule-registry code moved to untracked
  `local/`; tests use a neutral sample installation.
- 2026-10-18: Optional reset watch (`usage_controller/reset_watch.py`):
  outbound requests to configurable third-party trackers, off by default;
  sources, formats and intervals are policy and dashboard settings, not code.
  New state file `reset-watch.json` in `CLIPROXY_USAGE_STATE`.
- 2026-10-18: The Usage routing page shows times in each viewer's browser
  time zone (`<time>` elements, the server zone as fallback); `install.sh`
  prints the detected server zone and warns on UTC.
- 2026-10-24: Optional Conversation hold (`rules.session_hold`, off by
  default): the controller sets the proxy's `routing.session-affinity-ttl`
  through `PUT /v8/management/config/routing/session-affinity-ttl`; off leaves
  the proxy's own value alone.
- 2026-11-26: Agent changes through the MCP endpoint are queued in
  `agent-changes.jsonl` in the state directory and sent as phone
  notifications by `ha-publish`; `cliproxy-usage-ha.path` also watches that
  file at the default `~/.local/state/cliproxy-usage/` (adjust the unit if
  `CLIPROXY_USAGE_STATE` is moved).
- 2026-11-26: One-tap Undo on agent-change notifications: new user unit
  `cliproxy-usage-ha-listen.service` (`ha-listen`, enabled with the Home
  Assistant mirror; needs both secrets), MQTT topic `cliproxy/usage/command`,
  undo data in `agent-undo.json` in the state directory (24 hours), and a
  second Home Assistant automation (`cliproxy_usage_undo`) from
  `setup-home-assistant.py automation`.
- 2026-12-29: Banked resets are used automatically one minute before they
  expire (`rules.banked_auto_use`, on by default; dashboard switch and CLI). Relies
  on `cliproxy-usage.timer` running at least every 15 seconds.
- 2027-01-01: The controller uses only `/v8/management` routes
  (`/credentials`, `/credentials/fields`, `/credentials/status`,
  `/requests/api-call`), because CLIProxyAPI retires its built-in
  `/v0/management` ones. A `CLIPROXY_MANAGEMENT_URL` that still ends in
  `/v0/management` is read as v8. The plugin's own T3 hub routes stay under
  `/v0/management/plugins/usage-routing/t3`; plugin routes are not retired.
- 2027-01-01: Public release preparation (plugin 1.28.0). The settings file is
  now read before the modules, so `CLIPROXY_DIR` and the other values in it
  apply everywhere (before, only environment variables did for some). Key files
  (section 6), `usage.json` beside the page, release packaging
  (`scripts/package-plugin.sh`, `.github/workflows/`) and a clean-machine test
  (`scripts/test-fresh-install.sh`, CI only).
- 2027-01-01: `POST /limit` on the MCP endpoint sets one fixed limit for a
  desktop panel; new setting `CLIPROXY_LIMITS_URL` (none: read-only), shown as
  `limits_url` in `usage.json` (plugin 1.29.0).
- 2027-01-01: Start 5-hour windows (`rules.start_windows`, on by default; plugin
  1.30.0): a one-word message per account through the proxy's
  `POST /credentials/verify`. The model names are in the policy file and need
  changing when a provider retires one. Checked with CLIProxyAPI 8.1.38.
- 2027-01-01: Banked resets are also used when an account runs out and is unlikely
  to again before they expire (plugin 1.31.0, same switch). `history.json` keeps
  each account's use, hours seen and run-outs per day for it. The tests no longer
  use the live state directory.
