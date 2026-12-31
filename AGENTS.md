# cliproxy-usage-routing project instructions

Usage-aware account priorities and limits for CLIProxyAPI: a controller
(`usage_controller/`), a dashboard plugin (`plugin/usage-routing/`, which also answers
requests with a provider-style 429 while limits stop every account)
and an optional Home Assistant mirror. Read README.md first, then
docs/REFERENCE.md for the part you change.

## Ground rules

- **No secret values in this repository, its output or its logs.** The
  management key and broker password reach the code only as environment
  variables (injected by `bin/cliproxy-usage` through agent-secret, or a
  private EnvironmentFile). Never print, log or commit them.
- **Never read the proxy's `config.yaml` or `auths/`,** and never print
  Management API responses that carry values (`api-keys`, `config`, auth-file
  download), even "redacted": select fields in code and print only those.
  Auth file names and labels carry e-mail addresses: the status page, the
  journal and Home Assistant use aliases only.
- **Use the Management API only;** never patch proxy source or images.
- **Keep it portable.** `PORTABLE.md` lists every requirement and every
  setup-specific value that is (or must become) a setting. Update it in the
  same step as any change that adds or alters one, with a dated line in its
  change log. Setup values belong in `~/.config/cliproxy-usage/env`, not in
  code, units or tests.
- **One installation's own details stay out of Git.** If `AGENTS.local.md`
  exists next to this file, read and follow it as well. It holds the people,
  machines and preferences of one setup and is never committed; `local/`
  (untracked) holds that setup's hooks.
- **Tests:** keep `usage_controller/scoring.py` pure and covered; run
  `python3 -m unittest discover -s tests -t .` (plain python3) and
  `plugin/usage-routing/build.sh` before installing. Tests never touch the
  live policy file (`tests/__init__.py`); use `tests/fixtures.sample_policy()`.
- **UI changes:** build a preview of the page for the owner and deploy only
  after their approval. A replaced plugin file loads only after a proxy
  restart.
