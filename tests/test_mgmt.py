"""The Management API client speaks only to the v8 routes."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from usage_controller.mgmt import Management


class Handler(BaseHTTPRequestHandler):
    seen: list = []

    def reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.seen.append((self.command, self.path, json.loads(body) if body else None))
        out = {"files": [{"name": "a.json"}]} if self.command == "GET" else {"status_code": 200, "body": '{"ok": true}'}
        raw = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = do_PUT = reply

    def log_message(self, *args):
        pass


class Routes(unittest.TestCase):
    def setUp(self):
        Handler.seen = []
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def calls(self, version):
        api = Management("k", f"http://127.0.0.1:{self.server.server_port}/{version}/management")
        self.assertEqual(api.auth_files(), [{"name": "a.json"}])
        self.assertEqual(api.api_call({"method": "GET"}), (200, {"ok": True}))
        api.set_priority("a.json", 100)
        api.set_disabled("a.json", True)
        api.patch_plugin_config("usage-routing", {"x": 1})
        api.set_session_hold("10m")
        api.reset_cooldown("1")
        return Handler.seen

    def test_only_v8_routes_even_with_a_v0_setting(self):
        for version in ("v8", "v0"):
            Handler.seen = []
            with self.subTest(version):
                self.assertEqual([(m, p) for m, p, _ in self.calls(version)], [
                    ("GET", "/v8/management/credentials"),
                    ("POST", "/v8/management/requests/api-call"),
                    ("PATCH", "/v8/management/credentials/fields"),
                    ("PATCH", "/v8/management/credentials/status"),
                    ("PATCH", "/v8/management/config/plugins/configs/usage-routing"),
                    ("PUT", "/v8/management/config/routing/session-affinity-ttl"),
                    ("POST", "/v8/management/routing/cooldown/reset")])


if __name__ == "__main__":
    unittest.main()
