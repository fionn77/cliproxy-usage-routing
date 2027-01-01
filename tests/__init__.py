# Tests never read or write the live policy file: point it at a throwaway path
# (usage_controller.policy reads it when used, so import order does not matter).
import os
import tempfile

os.environ["CLIPROXY_USAGE_POLICY"] = os.path.join(tempfile.mkdtemp(prefix="cliproxy-usage-tests-"), "policy.json")
os.environ["CLIPROXY_AGENT_CHANGES"] = os.path.join(tempfile.mkdtemp(prefix="cliproxy-usage-tests-"),
                                                  "agent-changes.jsonl")
# Nor the live state, its locks or the page's status file, which a running controller uses.
os.environ["CLIPROXY_USAGE_STATE"] = tempfile.mkdtemp(prefix="cliproxy-usage-tests-")
os.environ["CLIPROXY_USAGE_STATUS"] = os.path.join(tempfile.mkdtemp(prefix="cliproxy-usage-tests-"), "status.json")
# Expected times in the tests are written for this zone.
os.environ["CLIPROXY_TIMEZONE"] = "Europe/Berlin"
