from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from usage_controller.t3_quota import QuotaServer


class T3QuotaTest(unittest.TestCase):
    def test_only_quota_windows_are_available_from_the_feed(self):
        now = datetime.now(timezone.utc)
        reset = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        status = {
            "at": now.isoformat(),
            "config_json": "private-controller-settings",
            "providers": [
                {"name": "claude", "accounts": [
                    {"account": "private-alias@example.test", "enabled": True,
                     "five_pct": 23.5, "five_reset_iso": reset, "week_pct": None},
                    {"account": "z-disabled", "enabled": False, "five_pct": 100},
                ]},
                {"name": "codex", "accounts": [
                    {"account": "temporary-hold", "enabled": False, "stopped": True,
                     "week_pct": 0, "week_reset_iso": "2000-01-01T00:00:00Z"},
                ]},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps(status))
            with QuotaServer(path, {"claude": "claude_pool", "codex": "codex_pool"}, 0) as server:
                worker = Thread(target=server.serve_forever)
                worker.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                try:
                    with urlopen(origin + "/t3-quota", timeout=2) as response:
                        body = response.read()
                        self.assertEqual(response.headers["Content-Type"], "application/json")
                    self.assertNotIn(b"private-", body)
                    result = json.loads(body)
                    self.assertEqual(result["version"], 1)
                    claude, codex = result["accounts"]
                    self.assertEqual(claude["providerInstanceId"], "claude_pool")
                    self.assertEqual(claude["windows"], [{
                        "id": "session", "kind": "session", "label": "5-hour",
                        "usedPercent": 76.5, "resetsAt": reset,
                    }])
                    self.assertEqual(codex["providerInstanceId"], "codex_pool")
                    self.assertEqual(codex["windows"], [{
                        "id": "weekly", "kind": "weekly", "label": "Weekly", "usedPercent": 100,
                    }])
                    for request, code in (
                        (Request(origin + "/v0/management/auth-files"), 404),
                        (Request(origin + "/t3-quota", method="POST"), 501),
                    ):
                        with self.assertRaises(HTTPError) as rejected:
                            urlopen(request, timeout=2)
                        self.assertEqual(rejected.exception.code, code)

                    status["usage_checked_at"] = (now - timedelta(minutes=11)).isoformat()
                    path.write_text(json.dumps(status))
                    with urlopen(origin + "/t3-quota", timeout=2) as response:
                        cached = json.load(response)["accounts"]
                    self.assertEqual(len(cached), 1)
                    self.assertEqual(cached[0]["windows"][0]["label"], "5-hour (cached)")

                    status["usage_checked_at"] = (now - timedelta(hours=4)).isoformat()
                    path.write_text(json.dumps(status))
                    with self.assertRaises(HTTPError) as stale:
                        urlopen(origin + "/t3-quota", timeout=2)
                    self.assertEqual(stale.exception.code, 503)
                finally:
                    server.shutdown()
                    worker.join()
