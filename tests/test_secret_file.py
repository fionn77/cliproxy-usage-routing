"""bin/cliproxy-usage takes a secret from an owner-only file, and refuses a shared one."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENTRY = Path(__file__).resolve().parents[1] / "bin/cliproxy-usage"


class SecretFile(unittest.TestCase):
    def run_status(self, mode, name="key"):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            key.write_text("secret-value\n")
            key.chmod(mode)
            settings = Path(tmp) / "env"
            # Port 9 refuses at once: getting that far means the key was found.
            settings.write_text(f"CLIPROXY_MANAGEMENT_KEY_FILE={Path(tmp) / name}\n"
                                "CLIPROXY_MANAGEMENT_URL=http://127.0.0.1:9/v8/management\n")
            env = {"HOME": tmp, "PATH": "/usr/bin:/bin", "CLIPROXY_USAGE_ENV": str(settings),
                   "CLIPROXY_USAGE_POLICY": f"{tmp}/policy.json", "CLIPROXY_USAGE_STATE": f"{tmp}/state",
                   "CLIPROXY_USAGE_STATUS": f"{tmp}/status.json"}
            done = subprocess.run([sys.executable, "-I", str(ENTRY), "status"], env=env,
                                  capture_output=True, text=True, timeout=30)
            return done.stdout + done.stderr

    def test_owner_only_file_is_used(self):
        out = self.run_status(0o600)
        self.assertNotIn("is not set", out)
        self.assertNotIn("KEY_FILE", out)
        self.assertNotIn("secret-value", out)

    def test_shared_or_missing_file_is_refused(self):
        self.assertIn("chmod 600", self.run_status(0o644))
        self.assertIn("cannot read", self.run_status(0o600, "nothing-here"))


if __name__ == "__main__":
    unittest.main()
