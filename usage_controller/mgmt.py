"""Minimal CLIProxyAPI Management API client (v8 routes, loopback only).

The management key comes from CLIPROXY_MANAGEMENT_KEY, injected by
`agent-secret exec`; it is sent only as a request header and never logged.
Upstream responses fetched through `api-call` are parsed, never printed.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

BASE = os.environ.get("CLIPROXY_MANAGEMENT_URL", "http://127.0.0.1:8317/v8/management")
NOT_FOUND = object()


class ManagementError(RuntimeError):
    pass


class Management:
    def __init__(self, key: str | None = None, base: str = BASE, timeout: float = 30):
        self.key = (key if key is not None else os.environ.get("CLIPROXY_MANAGEMENT_KEY", "")).strip()
        if not self.key:
            raise ManagementError("CLIPROXY_MANAGEMENT_KEY is not set; run through agent-secret exec")
        # Settings written before v0 was retired (2027-01-01) still name it.
        self.base = re.sub(r"/v0/management$", "/v8/management", base.rstrip("/"))
        self.timeout = timeout

    def _request(self, method: str, path: str, body=None, missing_ok=False):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            if missing_ok and exc.code == 404:
                return NOT_FOUND
            raise ManagementError(f"{method} {path}: HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise ManagementError(f"{method} {path}: {type(exc).__name__}") from None

    def auth_files(self) -> list:
        return self._request("GET", "/credentials").get("files") or []

    def api_call(self, call: dict) -> tuple[int, dict]:
        """Run an upstream request with a stored credential; returns (status, parsed body)."""
        result = self._request("POST", "/requests/api-call", call)
        status = int(result.get("status_code") or 0)
        try:
            body = json.loads(result.get("body") or "null")
        except ValueError:
            body = None
        return status, body if isinstance(body, dict) else {}

    def plugin_config(self, plugin_id: str) -> dict | None:
        """plugins.configs.<id> through the config API; None when absent.
        Reads only this subtree, never the client keys elsewhere in the config."""
        result = self._request("GET", f"/config/plugins/configs/{plugin_id}", missing_ok=True)
        return result if isinstance(result, dict) else None

    def patch_plugin_config(self, plugin_id: str, values: dict) -> None:
        self._request("PATCH", f"/config/plugins/configs/{plugin_id}", values)

    def session_hold(self) -> tuple[bool, str]:
        """(session affinity on, its TTL as stored, "" for the proxy default)."""
        on = self._request("GET", "/config/routing/session-affinity", missing_ok=True)
        ttl = self._request("GET", "/config/routing/session-affinity-ttl", missing_ok=True)
        return on is True, ttl if isinstance(ttl, str) else ""

    def set_session_hold(self, ttl: str) -> None:
        self._request("PUT", "/config/routing/session-affinity-ttl", ttl)

    def set_priority(self, name: str, priority: int) -> None:
        self._request("PATCH", "/credentials/fields", {"name": name, "priority": int(priority)})

    def send_tiny(self, name: str, model: str) -> None:
        """The proxy's account check: a one-word message through this account.
        The answer describes the credential, so nothing of it is kept."""
        self._request("POST", "/credentials/verify", {"name": name, "model": model})

    def reset_cooldown(self, auth_index: str) -> None:
        """Clear the proxy's routing cooldown for an account (after a banked reset)."""
        self._request("POST", "/routing/cooldown/reset", {"auth_index": auth_index})

    def set_disabled(self, name: str, disabled: bool) -> None:
        self._request("PATCH", "/credentials/status", {"name": name, "disabled": bool(disabled)})
