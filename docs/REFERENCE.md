# Reference

How each part behaves, every option and command, and why it is built this way.
Installation is in the [README](../README.md); requirements and settings are
listed in [PORTABLE.md](../PORTABLE.md).

## Why an external controller, not a scheduler plugin

CLIProxyAPI v8 has a plugin `scheduler.pick` hook. It was rejected because:

- In `pickNextLegacy` (`sdk/cliproxy/auth/conductor_selection.go`) the plugin
  runs **before** the session-affinity selector, and when it handles a pick
  the selector is skipped entirely. A plugin would have to re-implement
  session affinity (explicit session IDs, prefix matching, subagent
  inheritance) or move running conversations.
- It runs in-process as a C-ABI shared library: a fault can take the proxy
  down, and the scheduler API changed several times in a few weeks.
- The native mechanism already has the needed semantics: an established
  binding outranks priority; priority decides cold bindings, requests without
  a session and post-failover rebinding; failover is automatic when a bound
  credential becomes unavailable. Priority edits through
  `PATCH /credentials/fields` persist in the auth file and do not invalidate
  bindings.

So the controller only uses the Management API: `GET /credentials`,
`POST /requests/api-call` (provider usage endpoints through the stored credential, as
the dashboard's Quota page does), `PATCH /credentials/fields` (`priority`) and,
for account limits and confirmed access loss, `PATCH /credentials/status` (`disabled`). The plugin
only adds a page and a settings form.

## Accounts whose access has ended

While the controller is on, it disables an account when the proxy reports an
unavailable/error credential with an explicit invalid refresh grant, or an
existing usage check returns HTTP 401/403 with an explicit revoked refresh
credential, deactivated account, expired subscription or denied OAuth organization
access. Detection reuses native credential metadata and existing usage polls;
it adds no model requests or new timer. A cancellation is detected when the
provider reports loss of access, not in advance from billing state.

Only that credential is disabled through `PATCH /credentials/status`. Other
accounts keep routing normally. Generic 401/403, access-token expiry, missing
usage, 429/quota limits, network failures and server errors do not trigger a
permanent disable. The normal quota-limit recovery remains separate.

`auth_disabled` in `state.json` records a fixed reason and time. The existing
account note shows the recovery instruction; CLI reports/journal use an
`Access`/`access` action, never raw provider error text. These holds never
resume on a quota reset or when the controller is switched off. Existing
manual-disabled credentials remain untouched. After restoring the subscription
or signing in again through the proxy's normal OAuth flow, explicitly enable
the account: the **Enable** button on its Usage routing card (a signed-out card
also links to the Management Center's OAuth page), `cliproxy-usage
enable-account ALIAS`, or the proxy's own switch. A refresh/replacement
invalidates cached usage-failure evidence, and an explicit re-enable clears its
old hold/backoff.

Enable (button or command) turns the credential on, clears the controller's
holds and backoff for it, and checks access at once with one usage call. If the
provider still refuses the login, it is turned off again and the card says why
("Still signed out ..."). If the check succeeds while the proxy still carries
its old access-loss mark, that mark is ignored until the proxy updates the
credential again (`access_ok` in `state.json`, keyed on its `updated_at`).
The page sends it as the one-shot `enable_account_request` ("alias>nonce");
the outcome is kept 30 minutes in `enable_results`. Direct T3
logins are independent of the pool and are outside this controller's scope.

### On/off switch per account

Each account card has an On/Off switch at the top right (`cliproxy-usage
disable-account ALIAS` / `enable-account ALIAS` from the CLI). Off turns the
credential off in the proxy and drops any limit or Use-only hold on it, so it
counts as disabled by hand: limits, Use only and quota resets never turn it
back on. On is the same as Enable above, including the access check. An
account paused at a limit shows On (it is still in rotation and resumes on its
own). Turning off the last account that is on for a provider asks first. The
page sends `disable_account_request` ("alias>nonce"), handled like
`enable_account_request`; both outcomes share `enable_results`.

## Account limits: independent floors per window

Each account has separate 5-hour and weekly switches and percentages. When an
enabled window has less than its own percentage left, the controller disables
the credential. The proxy then serves new and running conversations from the
provider's other accounts; when every account of the provider is stopped or
disabled, requests to it fail until a window resets. The controller re-enables
the account once every enabled window is back above its limit (it keeps
reading a disabled account's usage through `api-call`); if that read fails, it
re-enables at the recorded reset time.

Each window also has a **Keep to pace** switch (`limits.ALIAS.WINDOW.pace`,
dashboard field `limit_<alias>_<window>_pace`, CLI `limit ALIAS --window
weekly pace` / `no-pace`). While it is on, the account is stopped whenever it
is more than 5 points over an even pace in that window (used % minus elapsed
% of the window, the same figure as the page's "Over pace" mark), and
re-enabled the moment time catches up; that moment is its `until`, so the
out-of-usage reply below names it. The 5 points are a setting per window
(`limits.ALIAS.WINDOW.pace_tolerance_pct`, 0-100, field
`limit_<alias>_<window>_pace_pct`, CLI `limit ALIAS --window weekly points
10`); the page's pace marks stay at 5. A 5-hour window that has not started yet
is never over pace. With both on, whichever floor is higher applies. There is
no hysteresis: at the line an account follows your use in small steps.

**Spend freely until** a time (`limits.ALIAS.WINDOW.pace_until`, an ISO time
or empty; dashboard field `limit_<alias>_<window>_pace_until`; CLI `limit
ALIAS until 07:00`, which sets the weekly window unless `--window` is given,
and `until off`) lets an account use as much as it likes before that time,
provided it is within that window's pace points when the time comes. Until
then the pace floor is the one due at that time, so a night's spend is fixed
up front, and the account is stopped once it is used up. This works whether
or not Keep to pace is on. A window that resets before the time can be used up
completely. Once the time passes the setting is ignored and Keep to pace
applies as it is set, so nothing needs undoing. A fixed floor still applies
throughout. On the page, the switch takes a time of day, meaning its next
occurrence in the viewer's zone.

On the 5-hour window the same setting means **100% at that time**: the 5-hour
fixed floor and Keep to pace wait until then and apply again after it, as
they were never changed. Before the time, the account is used freely while
everything it uses lands in windows that end by then: it may use up an open
window that resets by the time, but it starts no new window in the last 5
hours before it (a window resetting within 2 minutes counts as closed), and
a window still open at the time pauses it. CLI `limit ALIAS until 07:00 full`
sets both windows: on weekly pace and 5-hour at 100% at 07:00. Another
account takes over in those last hours unless Use only keeps the others
paused.

- It only re-enables accounts it disabled itself (`stopped` in the state
  file). An account disabled by hand is never touched; one re-enabled by hand
  while still below its limit is disabled again at the next run, so switch the
  limit off instead.
- Switching a window's limit off releases its hold, provided no other enabled
  window is below its own limit. Switching the `controller` master switch off
  releases every quota-limit hold (access-loss holds stay disabled).
- A limit stops an account on any reading that shows it below the floor, even
  an old one: usage only grows within a window, so an old reading is a lower
  bound until that window resets. Releasing it, or deciding that it is still
  above the floor, needs usage at most 15 minutes old.
- Between provider polls, the proxy's response headers (passive usage) keep an
  account in use current, so a stop follows within one 15-second cycle plus
  requests already in flight. Each changed reading is logged
  (`journalctl --user -u cliproxy-usage`, `usage:` lines) to trace a late stop.
- Only accounts with an alias have a limit. A new alias's fields appear on the
  Plugins page after the next run and a proxy restart (the plugin declares its
  fields at load time from `limit_fields` in the status file).

### Use only one account

**Use only** (`only.PROVIDER = {"account": ALIAS, "until": ...}`, dashboard
fields `only_<provider>` and `only_<provider>_until`, CLI `only ALIAS [until
07:00|used-up]` and `only off [PROVIDER]`) makes the controller stop the
provider's other accounts, with the reason `use only ALIAS`, and resume them
when it ends. `until` is empty (until switched off), `used-up` (until that
account cannot serve: stopped by its own limits, a window at 100%, or off by
hand or after access loss; then the others take over) or an ISO time. The
controller clears the setting when it ends, so it does not come back after a
reset. Combined with Spend freely until, "use only claude-home freely until
07:00" is two settings that both end at 07:00. While the account it names is
paused by its own limits, the others stay paused and clients get the limit
reply below, until the time or until it is back. Switching the controller off
resumes the others and keeps the setting. On the page: **Use only this
account** on each card, and a banner with **Use all accounts** while it is on.

### What clients see when every account is stopped or used up

With no account of a provider able to serve because of usage limits, the
proxy alone would answer "no auth available" (HTTP 503). Clients treat that as a server
fault: Claude Code retried 9 times and then printed nothing, Codex reconnected
for 28 seconds and then showed the raw error. Instead, the plugin's request
interceptor answers like the provider does when its usage is gone, one HTTP
429 per request:

- Claude-format requests (`/v1/messages`): Anthropic's `rate_limit_error` with
  the `anthropic-ratelimit-unified-*` headers (status `rejected`, reset,
  window). The error text includes the local reset time and a countdown such
  as `It resets at 19:10 (reset after 1h4m0s)`. T3 Code reads that countdown
  from Claude Code's 429 when the reset headers do not reach the thread.
- Other formats (`/v1/responses`, `/v1/chat/completions`): OpenAI's
  `usage_limit_reached` with `resets_at`, plus the `x-codex-*` headers for
  Codex models. Codex shows its own "You've hit your usage limit. Try again at
  7:10 PM."

The controller decides: `providers[].limit_block` in the status file is set
only when at least one account is held back by a limit and none is usable,
and lasts until the first held account is due back. Held back means stopped
by its account limit (back at its stop's `until`), or really used up: a window
at 100% used whose reset is still ahead *and* the proxy cooling the account
down (back at that window's reset; the later one if both are used up). The
cooldown condition keeps the reply to the case where the proxy would answer
503 itself: until the proxy has seen the provider's own 429, requests still go
upstream and that 429 passes through. `reason` (`account_limit`, `used_up`,
`mixed`) picks the message's ending. Accounts off by hand or after access loss
keep the proxy's own answer. The plugin maps
the requested model to a provider (`claude*` → claude; `gpt*`, `*codex*`,
`o<digit>*` → codex), never sees the request body
(`request_interceptor_omit_body_*`), ignores a status file older than 10
minutes or a block whose time has passed, and lets anything unexpected
through. A request with the header `X-Usage-Routing-Test: limit` gets the
reply as if blocked (marked `X-Usage-Routing-Test: simulated`) without
affecting other requests: point a client at the proxy with that header to see
it live (`ANTHROPIC_CUSTOM_HEADERS` for Claude Code, `http_headers` in a Codex
provider block).

Requests that bypass the proxy (the Claude or ChatGPT apps signed in directly)
are not limited.

### Show the next Claude pool reset in T3 Code

T3's CLIProxyAPI hub skips disabled credentials. When the controller pauses
one account at its floor and the others run out, the Session tooltip can
therefore miss the first account due back.

With plugin 1.26.0 or later, keep the ordinary hub and add a second
**CLIProxyAPI hub** in T3's **Settings → Providers → Usage providers**.
Use the same origin as the Claude provider, with the path
`/v0/management/plugins/usage-routing/t3`, and the same management key
through T3's protected settings. Only configure this on a trusted T3 server
that already holds the proxy's admin key. Name the hub **Paused accounts**.

When no Claude account is known to be ready, the second hub supplies a
Session window for each timed controller pause, even if another account’s
usage reading has expired. It shows zero usable quota until the pause
ends. T3 combines these with the ordinary hub's windows and shows the first
refill. The percentage is T3's estimate of the returning share of the pool.
Weekly readings come from the ordinary hub. Pauses disappear on refresh
when the pool reopens, the status expires or the hold ends. Check **Usage →
Limits → Refresh limits** after setup. Remove the second hub to undo the
display integration.

The plugin answers only its own authenticated account list and Claude
usage lookup from the local status snapshot. It uses aliases, sends no
provider requests and cannot redeem credits or route a model call.

## Your account order

Above each provider's cards are two lists, **5-hour window** and **Weekly**.
Drag an account between rows to move it, or onto a row to share that place
(the up and down arrow keys do the same); **Use automatic order** clears both.
Orders save and apply immediately and only affect new conversations.

The 5-hour list decides; the weekly list only breaks ties between accounts
sharing a 5-hour place. The first account takes new conversations until it
drops out of the `ok` class: under the 5-hour headroom, used up, or cooling
down. It also stops taking them when a limit disables it. Then the next
account takes over, and the first resumes once it recovers. Accounts sharing a
place in both lists are ordered by score. Scores, expiring-weekly-first and
anti-flapping otherwise apply only to the automatic order (both lists empty).
Unlisted accounts share the last place.

**Strict** or **Preferred** beside "Your order" chooses how the order is
followed (`order_mode_claude`, `order_mode_codex`; default strict). Strict is
the behaviour above. Preferred still starts on your order's first account,
but switches to another `ok` account when following the order would let that
account's weekly allowance expire unused. It switches when the forecast leaves
at least `waste_pct` (3) % of the week unused, and stays until under `keep_pct`
(1) %. The account whose week ends soonest goes first. The page summary then
reads "New conversations start on X · until about Mon 01:00, then Y. Otherwise
about N% of X's weekly allowance would expire unused Thu 18:00": the planner
plays X first forward hour by hour to when the forecast would leave it under
`keep_pct`, i.e. when your order takes over again. With so little use that X
never gets through it, it reads "until its week ends Thu 18:00".

The switch waits while an `ok` account with allowance left has a week ending
before X's: that allowance would be lost first. The planner then compares
"your order until that week resets, X after" with "X now" and switches at
once only if that wastes less in total; otherwise the summary reads "your
order; X first from Sat 05:00, when Y's week resets".

The forecast comes from your own use, recorded by the controller (not Home
Assistant) in `history.json`:

- Each cycle adds the weekly % used since the last reading to the current
  hour's bucket of its provider.
- It also tracks what a full 5-hour window costs each account in weekly terms
  (11% until 20 weekly % of use are seen).
- The planner averages each local hour of the day over the last
  `history_days` (14) and plays the coming week forward hour by hour in your
  order, including 5-hour caps and resets.
- Hours you are usually asleep add no use, so a 5-hour window resetting
  overnight costs nothing.

Until `min_history_hours` (72) of use are recorded, Preferred behaves like
Strict and says "learning your usage (N of 72 h)". These numbers live under
`preferred_order` in the policy file.

The 5-hour headroom (default 30% left, unless the window resets within 15
minutes) and anti-flapping's score margin and minimum interval (25%, 60
minutes) are edited inline in their **Routing settings** cards
(`five_hour_min_remaining_pct`, `five_hour_reset_grace_minutes` 0–300,
`anti_flapping_margin_pct` 0–200, `anti_flapping_min_interval_minutes`). Each
editable card shows **Reset to default** when it differs from `DEFAULTS` in
`policy.py`.

The orders are stored as `first_choice_<provider>` (5-hour) and
`weekly_choice_<provider>` (weekly): aliases best first, `,` between places,
`=` between accounts sharing one, empty for none. They map to `first_choice`
and `weekly_choice` in the policy.

Bars are solid for usage left. The light line marks even pace: the share of
the window's time still to run, which is what steady use would leave now. The
red line is the limit. The fill below it is faded, because the account is
switched off there, and the number beside the bar leaves it out: 91% with a
limit at 50% reads "50% held back · 41% left". While an account keeps to pace
its moving floor counts the same way, if it is higher. Both follow the red
line while it is dragged. Drag it out of the bar's left edge to set a limit
and back to the edge to remove it, then press Save.
Hovering over or tapping a bar explains the part under the pointer.

## Conversation hold

The proxy keeps a conversation on the account it started on (session
affinity) until it has been idle for the session-affinity TTL, 1 hour by
default. Every request resets that timer, including each tool step of a
working agent. The **Conversation hold** card in Routing settings sets it in
minutes (`session_hold`, `session_hold_minutes`, 1–10080, default 10); the controller
writes `routing.session-affinity-ttl` through the v8 config API and the proxy
applies it without a restart. Off (default) leaves the proxy's own value.

Set it just above the provider's prompt cache (Claude's default cache lasts 5
minutes, so 10 minutes): a conversation that is idle longer has lost its cache
anyway, and then follows the current priorities instead of draining a fallback
account. The TTL is proxy-wide, so it applies to every provider; providers
that keep a cache for hours (Codex) would rather hold longer. Changing the
value rebuilds the proxy's selector, so each open conversation moves to the
current first account once.

## Start 5-hour windows

A 5-hour window starts with the first message after the last one ended. With
**Start 5-hour windows** on (`start_windows`, the default), the controller sends
that message itself, so part of the five hours has already passed when you begin
and the next reset comes sooner.

- **Always** (`start_windows_when` = `idle`, the default): each
  account gets its next window as soon as the last one has ended, day and night.
- **At a time** (`daily`, `start_windows_time`, HH:MM in the controller's time
  zone): once a day. A window still running then is waited for; a time missed
  because the controller was off is made up for within five hours.

The message is the proxy's own account check (`POST /credentials/verify`): one
word, sent through that account only, with the provider's smallest model at low
effort (`rules.start_windows.models` in the policy file). Its answer is not read.
It counts towards the account's usage, though hardly measurably, and after a
weekly reset it may also be the message that starts the new week.

It runs after a usage check, so within a minute or so, and not with Usage updates
on Manual only. Accounts that are off, paused, cooling down, used up for the week
or kept at 100% for a set time are left alone, and so are plans without a 5-hour
window. After a failed message it waits 15 minutes, then twice as long each time
up to 5 hours, and the card says so. CLI: `disable start-windows`,
`set start-windows.when daily`, `set start-windows.time 07:00`.

## Reset watch: early resets announced on X

Providers sometimes reset every subscriber's usage early and say so on X
(Codex: its lead, @thsottiaux; Claude: @ClaudeDevs and team members). Reading
X needs its paid API, so `usage_controller/reset_watch.py` reads free
community trackers that follow those accounts. It is **off** by default
(`enable reset-watch`): it sends requests to third-party sites.

- **Sources** per provider (`reset_sources_<provider>` on the Plugins page,
  `rules.reset_watch.sources` in the policy): built-in names or any URL,
  comma-separated, main source first. Every listed source is checked, every
  `reset_watch_<provider>_minutes` (Codex 2, Claude 10; 0 skips), from the
  15-second timer run, outside the settings lock, in parallel, with a
  10-second timeout. Posts from all sources merge by X post id.

  | Name | Provider | What it reads |
  |---|---|---|
  | `codex-reset.com` | Codex | Tibo's timeline, re-read from X every minute and classified; announcements carry their expected window |
  | `codex-resets.com` | Codex | `/api/v1/status`: latest reset and a scheduled one |
  | `clauderesets.com` | Claude | `/api/v1/status`, curated from seven Anthropic accounts; announced resets, affected plans |
  | `claude-reset.com` | Claude | same API as codex-resets.com |
  | `limitreset.net` | either | `/api/v1/<provider>/events` (Codex data from codex-resets.com) |
  | `agentresets.com` | either | `/<provider>/feed.xml` |

- **Any other tracker:** paste its URL. A JSON response is matched to a
  known format by its shape; RSS, Atom and JSON Feed are read with keyword
  rules on each title (`FEED_RULES`). For a new JSON layout add a format to
  `rules.reset_watch.formats` and a named entry to `rules.reset_watch.catalog`
  in the policy file: a format lists where events sit (`"events[]"`), which
  field values make each kind (`reset`, `announced`, `banked`) and which
  fields hold the time, text, link and expected time (see `FORMATS`). Try a
  source first with `cliproxy-usage resets test URL [PROVIDER]`.
- **Times.** Trackers give UTC; the page shows the viewer's own zone (from
  the browser) with the announcer's beside it. An announcement
  without an expected time gets one from its words, read in
  `announcer_timezone` (San Francisco): "within 2 hours" is two hours after
  the post, "tomorrow before 10am PST" 10:00 Pacific the next day (PT, ET and
  UTC are understood), "today"/"by EOD PST" midnight there that day,
  "tomorrow" the next. The page and the card show it in your own zone with a
  countdown ("in 9 h 12 min").
- **Banked reset posts never act.** News of a reset you apply yourself (banked,
  "save for later") is reported and notified only; it never pauses limits. For
  the ones your accounts hold, see [Banked resets](#banked-resets).
- **What it does.** An announced reset is *pending* until the provider's own
  usage drops early (a reading 5+ points lower well before its window's
  reset: the reset landed), a tracker reports the reset, its expected time
  passes by 2 hours, or `announcement_hours` (24) pass. While pending, **Use
  reserve before resets** (`reset_watch_spend_reserve`, on) pauses that
  provider's account limits, so allowance the reset would wipe is used first;
  held accounts resume. A newly reported reset triggers a live usage check.
  Home Assistant notifies on an announcement, a reset, a banked reset (apply
  it yourself) and when no source of a provider has answered for an hour;
  `sensor.cliproxy_<provider>_reset_watch` (announced, quiet, down, off)
  carries the page's reset line, which the card (1.4.1+) shows above each
  provider's accounts in the same cases (`reset_watch: false` hides it).
- **Source health**, per source: *down* (no usable answer for an hour; a
  changed format counts), *stale* (its own refresh time stopped moving, for
  sources that refresh themselves: `stale_minutes` in the catalog, 60 for
  codex-reset.com) or *behind* (another source reported a reset over a day
  ago that it still lacks, more than 6 hours from anything of its own: it may
  no longer be maintained). Each change notifies, and so does recovery.
- **The page** shows a line above a provider's accounts only for what is
  still to come or needs fixing: a pending announcement (linked to the post),
  or a warning with a dot per source when a source is down, stale or behind. Past and banked
  resets are not shown (`cliproxy-usage resets` lists them; banked resets
  notify).
- **Trust.** The trackers are hobby sites. A post's scope (all users, one
  plan) is shown but not checked against your plan. A source's first answer
  only seeds history, so old posts never notify. State: `reset-watch.json`
  next to the controller state (public posts and source health only).

## Banked resets

A banked reset is a one-off reset of an account's usage that you apply
yourself, when you choose (Claude "reset grants", Codex "rate-limit reset
credits"); they expire after about a month. CLIProxyAPI's Management Center
uses them on its Quota page; `usage_controller/banked.py` follows the same
flow through `api-call`, so the Usage routing page and the CLI can too.

- **Seen with the usage checks.** Claude's usage check asks for the grants as
  well (`cedar_ember=1`); Codex's carries the credit counts, and its credit
  list (read at most every 30 minutes while one is available) the expiry.
- **The card** shows "1 banked reset · expires …" and a **Use** button, which
  asks for confirmation and saves `banked_reset_request` ("alias>nonce"); the
  settings run uses it and the card shows the outcome for 30 minutes. Use is
  disabled with the reason when the provider would refuse (e.g. Claude grants
  that need the account at its limit, a cooldown); OpenAI itself answers
  "nothing to reset" without spending a credit while the account is not
  limited.
- **Used when an account runs out** (**Use banked resets automatically** under
  Routing settings, on; `cliproxy-usage disable banked-auto-use` does the same).
  Once an account's week or 5-hour window is used up (nothing left, not merely
  paused at your limit), its reset is used at once if the account is unlikely to
  run out again before the reset expires:
  - *Week:* unless, at its pace of the last 14 days, the week after this one
    would also run out before the expiry.
  - *5 hours only:* when, going by how often that happened in the last 14 days,
    another time before the expiry is less likely than not.

  It waits when the window resets by itself soon (30 minutes, for a week 12
  hours), while a reset for everyone is announced (Reset watch), for a grant that
  doesn't clear that window, and until the account was seen for 72 hours. The
  provider is asked again first. After a refusal it tries again 6 hours later.
- **Used before it expires.** A banked reset still unused one minute before
  its expiry is used then, under the same switch.
  Only a reset that expires then is used, never one that lasts longer; the
  provider is asked again first. Errors are retried every 15 seconds until the
  expiry; a refusal is final (OpenAI and some Claude grants need the account at
  its limit). Scheduled usage polls pause for the last four minutes so a slow
  one cannot be in the way. It cannot work while the controller is off, the
  proxy is down or a `CLIPROXY_DEFER_UNITS` unit runs.
- **Safety.** One request id per attempt, reused for ten minutes, so retrying
  a lost answer cannot spend a second reset; after a reset the proxy's
  routing cooldown for the account is cleared and fresh usage is read.
- **Reminders** (Home Assistant): an account got a banked reset; an unused one
  expires within two days; one was used automatically, or an expiring one could
  not be. Home Assistant cannot use them.
- `cliproxy-usage banked` lists them; `cliproxy-usage banked use ACCOUNT`
  uses one (asks first; `--yes` skips the question).

## The dashboard plugin

`plugin/usage-routing` declares no scheduler or executor. It provides:

- **The limit reply** (request interceptor, body omitted): see
  [What clients see when every account is stopped or used up](#what-clients-see-when-every-account-is-stopped-or-used-up).
- **Settings on the Plugins page.** Its `ConfigFields` render as a form under
  Plugins → usage-routing and are stored in `plugins.configs.usage-routing` in
  the proxy config. The controller reads that subtree each run through
  `GET /v8/management/config/plugins/configs/usage-routing` (never the rest of
  the config, which holds client keys) and overlays it on the policy file.
  Fields: `controller`, `limit_<alias>_five_hour[_pct]`,
  `limit_<alias>_weekly[_pct]` with `_pace`, `_pace_pct` and `_pace_until` per window and account (alias with `_` for `-`),
  `expiring_weekly_first`, `five_hour_headroom` and its settings,
  `anti_flapping` and its settings, `reset_overrides`, `reset_watch`,
  `reset_watch_spend_reserve`, `banked_auto_use`, `start_windows`,
  `start_windows_when`, `start_windows_time`, `reset_watch_<provider>_minutes`,
  `reset_sources_<provider>`,
  `usage_refresh_seconds` (0/1/15/30/60/120/300; 1 is live), `first_choice_<provider>`, `weekly_choice_<provider>`,
  and the internal `usage_refresh_request`, `rename_account` and
  `banked_reset_request`
  (`dashboard_fields()` in `usage_controller/policy.py`). Invalid values are
  ignored with a warning. CLI changes write there too, and to the policy file
  as a fallback copy.
- **A "Usage routing" menu page** at
  `/v0/resource/plugins/usage-routing/status`, rendered from
  `$CLIPROXY_DIR/usage-status/status.json`, which every run writes
  (`usage_controller/status_page.py`). It shows % **left** with each account's
  limit on its bars, reset times, ordinal priorities and per-window pace
  (more than five points above elapsed time is over pace, more than five
  below under pace). The selected account is highlighted for **new
  conversations**.
  - **Usage updates** sets provider polling to 15/30 seconds, 1 minute
    (default), 2/5 minutes or Manual only. Claude's usage endpoint is asked
    live at most every 5 minutes per account (`fetch.min_live_seconds`),
    because it answers HTTP 429 to minute-level polling. A failed live check
    shows the newest passive or cached reading up to 30 minutes old
    (`cache_max_age_minutes`), with its time once it is over 5 minutes old.
    **Live (every second)** follows the usage headers that come back with
    every request through the proxy: `cliproxy-usage-live.service` (started
    by the next run, stopped when another option is chosen) checks them
    every second and rewrites the page only when something changed. It is
    read-only; providers are asked every minute and priorities and limits
    still apply on the 15-second timer. Idle accounts simply stay unchanged.
    **Update usage now** shortens the Claude spacing to one minute;
    rate-limit backoff (5, 10, 20 … 60 minutes) still applies.
  - The browser checks the cached status every second and patches values
    without a reload; hidden tabs pause. The page follows the dashboard's
    dark/light theme.
  - Plugin resource pages are not authenticated by the proxy, so the file
    holds only short names, numbers and reasons. Anyone who can reach the
    proxy port can read it.
- **The same numbers as JSON** at
  `/v0/resource/plugins/usage-routing/usage.json`, for other programs such as
  a desktop panel, so none has to parse the page. Like the page it needs no
  key and holds only what the page shows. `schema` is 1; fields are only ever
  added to it. `checked` is when usage was last read, `stale` means the
  controller seems to have stopped, and `problem` says why there is no usage.
  Each account has `on`, `paused`, `next` (new conversations start here),
  `why` and its `windows` (`five_hour`, `weekly`) with `left` in %,
  `resets_at`, `limit` (null when off), `keep_pace` and `pace_points`.
  `limits_url` says where a program may set limits, "" for read-only (see
  [Setting limits from another program](#setting-limits-from-another-program)).
- **Inline editing on that page.** Each window has its own toggle,
  percentage and Save button; an enabled limit shows a draggable red line.
  The pencil next to a name renames the account. Saves use
  `PATCH /v8/management/config/plugins/configs/usage-routing`, signed with the
  management key the dashboard keeps in this browser (`localStorage`
  `cli-proxy-auth`, only present with "Remember password"); otherwise the page
  asks for the key and keeps it in `sessionStorage` for the tab. Without a
  valid key the page stays read-only. The page's one script is allowed by a
  SHA-256 CSP hash (`connect-src 'self'`), computed at build time.
- **`cliproxy-usage.path`** watches `$CLIPROXY_DIR` (the readable parent of
  the root-only `config.yaml`) and starts `cliproxy-usage-settings.service`
  at once on a save. The watch is non-recursive, so auth and status writes in
  child directories do not trigger it. The controller never writes
  `config.yaml`, so it cannot loop.

Mount `plugins` and `usage-status` read-only, so the plugin store cannot
install anything. If an upstream update rejects the plugin (ABI or schema
change), the page and form disappear but the stored values stay, and the
controller keeps reading them.

## How a decision is made

On each cycle, deterministic scoring per provider, with no model calls:

1. Read each enabled (or limit-stopped) account's usage: live when a poll is
   due (Claude `/api/oauth/usage`, Codex `wham/usage`), else the proxy's
   recorded rate-limit headers or the last reading. Failed polls back off.
   Retry delays stop growing at `fetch.backoff_max_minutes`, even after a
   long failure streak; an unavailable account must not stop the controller.
2. Apply account limits (above). A stopped account leaves the ranking. If any
   remaining enabled account has no usage data, **hold**: change no
   priorities.
3. Put each account in a class, best first: `ok`, `low-5h`, `exhausted`,
   `cooling` (proxy marks it unavailable).
4. Follow the manual order if one is saved (in the preferred mode, unless the
   forecast says another account's weekly allowance would expire unused);
   otherwise score within a class:
   with expiring-weekly-first, weekly % left per hour until the weekly reset;
   otherwise weekly % left. Anti-flapping keeps the current account unless the
   best one is clearly better and the minimum interval has passed.
5. Preferred gets priority 100, the rest 90, 80, … (minimum 10) in rank
   order, so the proxy's failover follows the ranking. Only changed values
   are written. Disabled accounts are left untouched.

## Options

All live in one policy file, `~/.config/cliproxy-usage/policy.json`
(`CLIPROXY_USAGE_POLICY`; created on the first change; missing keys use
`DEFAULTS` in `usage_controller/policy.py`).

| CLI name | Default | Behaviour |
|---|---|---|
| `controller` | on | Master switch. Off: read-only, no priority writes; accounts stopped by a limit are re-enabled. |
| `expiring-weekly-first` | on | Prefer weekly capacity that expires soonest (use it or lose it). |
| `five-hour-headroom` | on | Avoid accounts with < `min_remaining_pct` (30) % of the 5-hour window left, unless it resets within `reset_grace_minutes` (15). |
| `anti-flapping` | on | Switch preferred account only on a `margin_pct` (25) % better score and at most every `min_interval_minutes` (60). |
| `reset-overrides` | **off** | Entries "account X actually resets at T" (five_hour or weekly) replace the reported reset time while T is in the future and earlier than reported. |
| `reset-watch` | **off** | Check public trackers for early resets announced on X; `spend_reserve` (on) pauses account limits while one is pending. See "Reset watch". |
| `banked-auto-use` | on | Use a banked reset when its account runs out and is unlikely to again before the reset expires, else one minute before it would expire unused. See "Banked resets". |

Window limits are **off** for every account by default, at 15 %.

Old shared settings (`limits.ALIAS.enabled` / `min_remaining_pct` and the old
`limit_<alias>` / `_pct` dashboard keys) remain migration fallbacks; the
per-window `five_hour` and `weekly` objects take precedence.

### Account names

The proxy labels accounts by e-mail address, which must not appear on the
page. So each run (`usage_controller/naming.py`) gives a newly signed-in
account `<provider>-<mail domain>`, for example `codex-outlook`, then `-2`,
`-3`, and saves it in `aliases` with an off limit entry. Rename with the
pencil on the Usage routing page or `cliproxy-usage rename OLD NEW`; limits,
manual order, overrides and dashboard fields move to the new name.

## Commands

`cliproxy-usage` (linked into `~/.local/bin`) reads the settings file and
injects secrets as described in the README.

```sh
cliproxy-usage status              # live usage, resets, priority, class, options (no writes)
cliproxy-usage status --cached     # the last run, no network
cliproxy-usage run --dry-run       # decision table without writing
cliproxy-usage limit claude-work on 15   # set both windows to 15 % left
cliproxy-usage limit claude-work on 25 --window five_hour
cliproxy-usage limit claude-work off
cliproxy-usage set five-hour-headroom.min_remaining_pct 20
cliproxy-usage set first_choice.claude claude-work,claude-gmail
cliproxy-usage set weekly_choice.claude claude-gmail=claude-work   # shared place
cliproxy-usage set first_choice.claude '""'         # no 5-hour order
cliproxy-usage override add claude-work weekly 2026-10-16T09:00 announced early reset
cliproxy-usage override list | remove N | prune
cliproxy-usage enable reset-watch
cliproxy-usage set reset-watch.sources.codex "codex-reset.com, codex-resets.com"
cliproxy-usage banked              # banked resets per account (expiry, usable now)
cliproxy-usage banked use claude-work   # use one (asks first)
cliproxy-usage resets              # sources, pending announcement, last reset
cliproxy-usage resets check        # check every source now
cliproxy-usage resets test https://example.org/feed.xml claude   # how a source would be read
cliproxy-usage limit claude-work until 07:00      # spend freely until 07:00, on weekly pace then
cliproxy-usage limit claude until 07:00           # the same for every Claude account
cliproxy-usage limit claude-work until 07:00 full # ... and the 5-hour allowance at 100% at 07:00
cliproxy-usage limit claude-work --window weekly pace points 10
cliproxy-usage only claude-work until 07:00       # pause the other Claude accounts until 07:00
cliproxy-usage only claude-work until used-up     # ... until this one cannot serve
cliproxy-usage only off claude
cliproxy-usage mcp                 # MCP endpoint for agents (the service runs this)
cliproxy-usage rename claude-gmail claude-personal
cliproxy-usage policy              # effective policy
```

## MCP server for agents (optional)

`cliproxy-usage mcp` serves an [MCP](https://modelcontextprotocol.io) endpoint
(Streamable HTTP with JSON responses, stdlib only), so an agent can be asked in
plain words: "use claude-home as much as you like until 7", "use only
codex-gmail until it is used up", "how much has claude-gmail got left?". Its
tools are fixed: `usage_status` (read-only), `spend_freely_until`, `use_only`,
`use_all_accounts`, `end_early`, `keep_to_pace` and `stop_below`. They write exactly what
the page and CLI write (`usage_controller/settings.py`), wait for the
controller's next run and report the result, including how much of the week
a spend-until leaves to use. "Use claude-home freely until 7, 100% at 7" sets
`spend_freely_until` with `five_hour_full`: weekly pace and a full 5-hour
allowance at 07:00 in one call. The setting tools also take a provider (`claude`,
`codex`) for every account of it, so "use Claude freely until 7" leaves no
account running free when another pauses. They never return credentials, auth file names or
e-mail addresses.

Time-limited requests end on their own, and agents cannot stretch them.
`stop_below` and `keep_to_pace` take an optional `until`; a timed `use_only`
that replaces another Use only setting counts too. What each one replaces is
kept in the policy file's `restore` list, and the controller puts it back at
that time (nested changes unwind in order, so the state from before the first
one returns). Spend-until times are cleared once they pass. The MCP endpoint
refuses any request that would keep a temporary setting in force longer: a
later spend-until or Use only end, an open-ended or used-up Use only over a
timed one, or a lasting or later change to a field under a temporary one.
Shortening is allowed, and `end_early` puts everything back now. A setting
changed by hand while a temporary change runs (on the page, for example)
is kept at the end; only fields still at the temporary value go back.

Every setting change through MCP also carries `user_words`, the user's
latest message quoted. Words that ask for no usage change (no mention of
usage, an account, a provider, a limit, pace, a floor or the like, as in
"continue where you left off") are refused and nothing is written.
Extending a temporary setting needs words that also ask to extend or
continue ("continue the usage plan", "extend the usage until 9"); its
put-back then moves to the new end. The page and CLI can always extend.

Each change an agent makes this way also goes to the phone (with Home
Assistant set up): "Agent changed usage settings", what it did and the
words it quoted. The MCP server queues it in `agent-changes.jsonl`;
`cliproxy-usage-ha.path` watches that file and `ha-publish` sends it.
The notification has an **Undo** button: Home Assistant publishes
`{"undo": ID}` on `cliproxy/usage/command`, and `cliproxy-usage ha-listen`
(`cliproxy-usage-ha-listen.service`, needs the broker password and the
management key) puts the settings that change touched back to how they were
before it, once, within 24 hours, and only if they have not changed since;
the result replaces the notification. `scripts/setup-home-assistant.py
automation SERVICE` saves both Home Assistant automations. `usage_status` lists
pending put-backs, and replies name an end time they replace.

- Enable it with `CLIPROXY_MCP=1` in the settings file and rerun
  `scripts/install.sh` (`cliproxy-usage-mcp.service`). It listens on
  `CLIPROXY_MCP_HOST:CLIPROXY_MCP_PORT`, default `127.0.0.1:8318`.
- It has no login of its own: whoever reaches it can change these settings.
  Keep it on loopback and publish it only to your own devices. With Tailscale
  Serve, mount it on the proxy's existing port, for example
  `tailscale serve --bg --https=8451 --set-path /usage-mcp http://127.0.0.1:8318`,
  so the tailnet policy for that port decides who reaches it. Browser
  requests (an `Origin` header) are refused.
- Add it to each agent once, at user level, so every project has it:
  `claude mcp add --scope user --transport http cliproxy-usage URL` (with
  `CLAUDE_CONFIG_DIR` for each extra Claude home) and
  `codex mcp add cliproxy-usage --url URL` (with `CODEX_HOME` for each Codex
  home). URL is `http://127.0.0.1:8318/mcp` on the proxy host and the
  published address elsewhere.

### Setting limits from another program

The same service takes `POST .../limit` with `{"account": "claude-home",
"window": "five_hour", "percent": 30}` (`weekly` for the other window, `null`
for no limit), so a desktop panel can change a limit without the management
key. It changes that one fixed limit and nothing else, answers once the
controller applied it (`{"saved": true, "applied": true}`), and counts as a
change made by hand: no phone notice, and a temporary setting leaves it alone
at its end. Like the MCP tools it has no login and refuses browser requests.

It is off for other programs until `CLIPROXY_LIMITS_URL` in the settings file
says where the service is published: a path on the proxy's own address
(`/usage-mcp` for the Tailscale Serve example above) or a full address such as
`http://127.0.0.1:8318`. `usage.json` then carries it as `limits_url`. Whoever
can reach that address can change limits.

## Home Assistant (optional): sensors, widgets and phone notifications

`usage_controller/home_assistant.py` mirrors `status.json` into Home
Assistant over MQTT, using a broker-only login (for example on the Mosquitto
app). It holds no Home Assistant token and reads only the status file, never
the proxy, so a broken link cannot affect routing. `usage_controller/mqtt.py`
is a minimal stdlib MQTT 3.1.1 client.

- **Trigger:** `cliproxy-usage-ha.path` starts `cliproxy-usage-ha.service`
  (`cliproxy-usage ha-publish`) on every status write. Transient broker
  failures exit 0; the service fails only after 30 minutes without a
  successful publish.
- **Entities** (retained MQTT discovery, one device per account and per
  provider):
  - Per account: `sensor.cliproxy_<account>_5h_left`, `_week_left`, `_left`
    (the lower of the two), `_5h_reset`, `_week_reset` and `_status`
    (available, cooling, paused, used_up or off; attributes carry back time,
    rank, limit, reason, pace and the card's fields), plus `_access` (ok,
    signed_out or access_ended), so an account signed out or without a
    subscription reads differently from one switched off by hand. This also
    covers a credential CLIProxyAPI disabled itself (`disabled (invalid grant)`).
  - Accounts follow the proxy: a new login gets its entities on the next status
    write, and a removed one has them deleted (empty retained discovery).
  - Per provider: `sensor.cliproxy_<provider>_summary`
    (e.g. `gmail 100% · work 59%`), `_available_accounts`, `_routing_to`,
    `_next_account_back` and `_usage_checked`.
  - States are sent when they change, plus every 10 minutes; `expire_after`
    makes them unavailable after an hour without data.
- **Notifications:** transitions go to `cliproxy/usage/event` (QoS 1, not
  retained): an account paused at its limit or used up (with the reset time),
  available again, or a provider with no usable account left (high importance,
  `CLIProxy alerts` channel). An account counts as available again only when
  both its 5-hour and weekly windows are known to have room; an account with a
  used-up window is not usable even while the proxy calls it cooling, and an
  unknown reading changes nothing. Ordinary drift sends nothing. Each account and
  provider has its own `tag`, so a newer message replaces the older one.
- **Dashboard card:** `ha-card/cliproxy-usage-card.js`
  (`type: custom:cliproxy-usage-card`) draws the Usage routing cards from the
  `_status` sensors. It is read-only; its header links to `link:` or
  `CLIPROXY_STATUS_URL`. Copy it to `/config/www/` (or paste the one-line
  installer from `ha-card/make-installer.sh` into a terminal on Home
  Assistant and compare the printed SHA-256), then add the Lovelace module
  resource `/local/cliproxy-usage-card.js?v=<sha prefix>`; bump `v` after each
  reinstall.
- **Card places:** with your own order each account shows its place in the
  5-hour and weekly lists ("5h 1 · Week 2", read-only); with the automatic
  order its priority.
- **Phone widget:** `usage_controller/widget_image.py` (Pillow) draws compact
  cards as `image.cliproxy_usage_cards`; add it with the Companion app's
  Picture widget. Text alternative: a Template widget with
  `{{ states('sensor.cliproxy_claude_summary') }}`.

**Set up** with a temporary Home Assistant admin token in `HASS_TOKEN` (and
`HASS_URL`); revoke it afterwards:

```sh
python3 -I scripts/setup-home-assistant.py inspect        # version, MQTT, notify services, broker logins
python3 -I scripts/setup-home-assistant.py broker-login   # add the login; restarts Mosquitto
python3 -I scripts/setup-home-assistant.py automation notify.mobile_app_<phone>
scripts/install.sh                                        # enables the mirror once CLIPROXY_MQTT_HOST is set
cliproxy-usage ha-publish --test-event
```

Verify: `systemctl --user is-active cliproxy-usage-ha.path`;
`~/.local/state/cliproxy-usage/home-assistant.json` has a fresh `ok_at` and
no `failing_since`; a test event reaches the phone.

Remove: `systemctl --user disable --now cliproxy-usage-ha.path`, delete the
MQTT devices in Home Assistant, the automation and the broker login.

## Files and schedule

- Settings: `~/.config/cliproxy-usage/env`. Policy:
  `~/.config/cliproxy-usage/policy.json`. State (preferred account, accounts
  stopped by a limit, backoff, sanitized usage cache, last decision; no
  tokens or keys): `~/.local/state/cliproxy-usage/state.json`
  (`CLIPROXY_USAGE_STATE`). Usage history for the preferred order (hourly
  use per provider for 28 days, per-account window floors and 5-hour costs):
  `history.json` beside it.
- `cliproxy-usage.timer`: a lightweight check every 15 seconds.
  `run --scheduled` polls providers only when the saved interval is due;
  `run --settings-only` applies saved settings without provider calls.
  Provider polling holds a poll lock outside the short state commit lock, so
  settings commit during slow network calls; each commit re-reads the latest
  settings. Runs wait while a unit in `CLIPROXY_DEFER_UNITS` is active and
  skip when the proxy is unreachable. A run takes seconds; the service
  timeout is 150 seconds. With the reset watch on, a run first checks the
  due tracker sources (at most 10 seconds, in parallel; state in
  `reset-watch.json`, its own lock).
- `cliproxy-usage-live.service`: the live mode's one-second loop (above),
  about 0.5% of one CPU core while it runs.
- `cliproxy-usage-ha.path` publishes to Home Assistant after each status
  rewrite; the service pauses 5 seconds first, so a burst (live mode, a
  proxy restart) becomes one publish and never hits systemd's start limit.
- Journal: `journalctl --user -u cliproxy-usage` (aliases only).

## Stop or roll back

```sh
cliproxy-usage disable controller   # stop writing, keep the timer
cliproxy-usage reset-priorities     # all managed accounts back to priority 0 (plain round-robin)
systemctl --user disable --now cliproxy-usage.timer cliproxy-usage.path
```

If usage polling breaks after a proxy update (Management API change), the
controller holds the last priorities and logs the error; the proxy keeps
routing and failing over on its own. Priorities live in the auth files.

## Tests

```sh
python3 -m unittest discover -s tests -t .   # never touches the live policy (tests/__init__.py)
plugin/usage-routing/build.sh                # Go vet, tests and build
```

## Known limits

- Only Claude and Codex usage parsers exist. Model-scoped weekly windows
  (e.g. Claude `seven_day_opus`) are not scored; the overall weekly window is.
- Usage from direct (non-pooled) logins of the same accounts is included,
  because the provider usage endpoints report the whole account.
- Priority shapes cold bindings only; it cannot move an existing session.
