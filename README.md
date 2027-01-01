# Usage routing for CLIProxyAPI

Use several Claude and Codex subscriptions behind one
[CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) without watching
their limits yourself. Usage routing reads each account's real 5-hour and
weekly usage, starts new conversations on the right account, and stops an
account before it runs out.

![The Usage routing page, with made-up accounts](docs/images/usage-routing.png)

- **Your order, or automatic.** Drag accounts into the order you want, or let
  it use the weekly allowance that expires soonest first.
- **Limits per account.** Stop at a percentage left, keep to an even pace, or
  spend freely until a time you choose.
- **Running conversations stay put.** Only new ones follow the order, so the
  prompt cache keeps working.
- **5-hour windows start by themselves**, so the next reset comes sooner.
- **Clear answers when everything is used up.** Claude Code and Codex show
  their own "limit reached" message with the reset time instead of an error.
- **Optional extras:** Home Assistant sensors and phone notifications, an MCP
  server so an agent can change limits for you, and a
  [panel for the Omarchy bar](https://github.com/fionn77/omarchy-usage-routing).

## How it works

There are two parts, and you need both:

| Part | What it does |
|---|---|
| **Controller** (Python, no dependencies) | Runs beside the proxy as a systemd user timer. Reads usage and sets account priorities through the Management API. |
| **Plugin** (`usage-routing`, Go) | Adds the **Usage routing** page and its settings to the proxy's dashboard. On its own, the page stays empty. |

## Requirements

- Linux on x86-64 with systemd and Python 3.11 or newer
- CLIProxyAPI v8 in Docker, using its official image, and its management key

It has been tested on Ubuntu 24.04 with CLIProxyAPI v8.1.38, v8.1.44 and v8.2.0. Other
platforms, and the proxy without Docker, aren't supported yet.

## Install

The examples assume the proxy's folder (the one with `config.yaml`) is
`~/cliproxy`.

1. **Get the controller and create the folders.**

   ```sh
   git clone https://github.com/fionn77/cliproxy-usage-routing.git ~/cliproxy-usage-routing
   mkdir -p ~/cliproxy/plugins ~/cliproxy/usage-status ~/.config/cliproxy-usage
   ```

2. **Mount both folders** in the proxy's `docker-compose.yml`, then run
   `docker compose up -d`:

   ```yaml
   volumes:
     - ./plugins:/CLIProxyAPI/plugins
     - ./usage-status:/CLIProxyAPI/usage-status:ro
   ```

3. **Turn on plugins** in the proxy's `config.yaml`:

   ```yaml
   plugins:
     enabled: true
   ```

4. **Install the plugin.** Choose **Usage routing** in the plugin store of the
   proxy's dashboard. Or download the zip from
   [Releases](https://github.com/fionn77/cliproxy-usage-routing/releases) and
   unpack `usage-routing.so` into `~/cliproxy/plugins`.

5. **Store the management key** in a file only you can read. This asks for it
   without showing it:

   ```sh
   (umask 077; read -rsp 'Management key: ' k && printf '%s\n' "$k" > ~/.config/cliproxy-usage/management-key)
   ```

6. **Write the settings** to `~/.config/cliproxy-usage/env`:

   ```sh
   CLIPROXY_DIR=/home/you/cliproxy
   CLIPROXY_MANAGEMENT_KEY_FILE=/home/you/.config/cliproxy-usage/management-key
   ```

7. **Start the controller**, then restart the proxy once so it loads the page:

   ```sh
   ~/cliproxy-usage-routing/scripts/install.sh
   ~/.local/bin/cliproxy-usage run
   ~/.local/bin/cliproxy-usage dashboard-init
   docker compose -f ~/cliproxy/docker-compose.yml restart
   ```

Open the proxy's dashboard and choose **Usage routing** in the menu.
`cliproxy-usage status` shows the same in a terminal. To keep the controller
running while you are logged out, run `sudo loginctl enable-linger $USER`.

All settings are in [PORTABLE.md](PORTABLE.md#8-settings-formerly-setup-specific-values).

## Update

```sh
git -C ~/cliproxy-usage-routing pull && ~/cliproxy-usage-routing/scripts/install.sh
```

Update the plugin in the plugin store, then restart the proxy.

## Remove

```sh
~/.local/bin/cliproxy-usage disable controller   # accounts it paused are turned back on
~/.local/bin/cliproxy-usage run
~/.local/bin/cliproxy-usage reset-priorities
systemctl --user disable --now cliproxy-usage.timer cliproxy-usage.path
rm ~/.config/systemd/user/cliproxy-usage* ~/.local/bin/cliproxy-usage
```

Then remove the plugin in the dashboard. Your settings stay in
`~/.config/cliproxy-usage` and the usage history in
`~/.local/state/cliproxy-usage` until you delete them.

## Good to know

- **Who can see it:** the proxy doesn't ask for a key on plugin pages. Anyone
  who can reach the proxy's port can see account names, percentages and
  limits, but not change them. Keep the port on your own network. Changing
  limits without the key, from agents or a desktop panel, needs the optional
  MCP server and is off by default.
- **What it sends:** usage requests to Anthropic and OpenAI, through your
  proxy and with the accounts signed in there. To start 5-hour windows it also
  sends each account one word whenever none is running; that is on by default
  and has a switch under Routing settings. The optional reset watch, off
  by default, also reads public tracker sites.
- **Your subscriptions' terms apply.** Check that using several accounts
  through a proxy is allowed for yours.
- This is an independent project, not affiliated with CLIProxyAPI, Anthropic
  or OpenAI.

## More

- [Reference](docs/REFERENCE.md): every rule, option and command, the
  [MCP server](docs/REFERENCE.md#mcp-server-for-agents-optional) and
  [Home Assistant](docs/REFERENCE.md#home-assistant-optional-sensors-widgets-and-phone-notifications)
- Build the plugin yourself: `plugin/usage-routing/build.sh` (needs Docker)
- Run the tests: `python3 -m unittest discover -s tests -t .`

MIT License, see [LICENSE](LICENSE).
