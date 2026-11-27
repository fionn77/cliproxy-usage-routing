"""Serve the controller's cached subscription windows in T3's HTTP quota format."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path


QUOTA_PATH = "/t3-quota"
PROVIDERS = {"claude": "Claude", "codex": "Codex"}
WINDOWS = (("five", "session", "5-hour"), ("week", "weekly", "Weekly"))


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def quota_snapshot(status, instances, now):
    published = timestamp(status.get("at"))
    if published is None or published > now:
        raise ValueError("quota snapshot is stale")
    checked = min(published, timestamp(status.get("usage_checked_at")) or published)
    age = now - checked
    if age > timedelta(hours=3):
        raise ValueError("quota snapshot is stale")
    cached = age > timedelta(minutes=10)

    accounts = []
    for provider in status["providers"]:
        name = provider["name"]
        if not instances.get(name):
            continue
        rows = sorted(provider["accounts"], key=lambda row: row["account"])
        occurrences = Counter()
        for number, row in enumerate(rows, 1):
            account = row["account"]
            occurrences[account] += 1
            if not (row["enabled"] or row.get("stopped")):
                continue
            identity = sha256(account.encode()).hexdigest()[:16]
            label = f"{PROVIDERS[name]} account {number}"
            windows = []
            for prefix, kind, title in WINDOWS:
                left = row.get(f"{prefix}_pct")
                if type(left) not in (int, float) or not 0 <= left <= 100:
                    continue
                reset = timestamp(row.get(f"{prefix}_reset_iso"))
                if cached and reset is not None and reset <= now:
                    continue
                window = {
                    "id": kind,
                    "kind": kind,
                    "label": f"{title} (cached)" if cached else title,
                    "usedPercent": round(100 - left, 1),
                }
                if reset is not None and reset > now:
                    window["resetsAt"] = reset.isoformat().replace("+00:00", "Z")
                windows.append(window)
            if windows:
                accounts.append({
                    "id": f"{name}-{identity}-{occurrences[account]}",
                    "label": label,
                    "providerInstanceId": instances[name],
                    "windows": windows,
                })
    return {"version": 1, "accounts": accounts}


class QuotaHandler(BaseHTTPRequestHandler):
    timeout = 2

    def do_GET(self):
        if self.path != QUOTA_PATH:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            status = json.loads(self.server.status_file.read_text(encoding="utf-8"))
            snapshot = quota_snapshot(status, self.server.instances, datetime.now(timezone.utc))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "Quota snapshot unavailable")
            return
        body = json.dumps(snapshot, allow_nan=False).encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class QuotaServer(HTTPServer):
    def __init__(self, status_file, instances, port):
        super().__init__(("127.0.0.1", port), QuotaHandler)
        self.status_file = status_file
        self.instances = instances


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("status_file", type=Path)
    args = parser.parse_args()
    instances = {provider: os.environ.get(f"CLIPROXY_T3_{provider.upper()}_INSTANCE")
                 for provider in PROVIDERS}
    if not any(instances.values()):
        parser.error("set CLIPROXY_T3_CLAUDE_INSTANCE or CLIPROXY_T3_CODEX_INSTANCE")
    port = int(os.environ.get("CLIPROXY_T3_QUOTA_PORT", "8319"))
    with QuotaServer(args.status_file, instances, port) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
