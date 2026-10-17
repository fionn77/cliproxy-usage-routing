# Tests never read or write the live policy file: point it at a throwaway path
# before usage_controller.policy computes POLICY_PATH on import.
import os
import tempfile

os.environ["CLIPROXY_USAGE_POLICY"] = os.path.join(tempfile.mkdtemp(prefix="cliproxy-usage-tests-"), "policy.json")
# Expected times in the tests are written for this zone.
os.environ["CLIPROXY_TIMEZONE"] = "Europe/Berlin"
