"""Rate limits are transient provider signals, independent of call counters."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from turn import decode


class RateLimitAlertTests(unittest.TestCase):
    def test_no_account_fields_allowed(self):
        with self.assertRaises(ValueError):
            decode(b'{"type":"rate_limit_reached","text":"private"}\n')

    def test_alert_is_negotiated_and_does_not_survive_restart(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), TemporaryDirectory() as directory:
                root = Path(directory)
                workspace = root / "workspace"
                workspace.mkdir()
                state = root / "history"
                adapter = root / "adapter.py"
                adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture"}))
if request.get("rate_limit_alert"):
    print(json.dumps({"type": "rate_limit_reached"}))
print(json.dumps({"type": "done", "status": "success"}))
''', encoding="utf-8")
                capabilities = ("rate_limit_alert",) if enabled else ()
                providers = {"fixture": Provider("fixture", "Fixture", capabilities, adapter)}
                backend = Backend(workspace, state, providers)
                try:
                    backend.send(backend.create(), "test")
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        run = backend.snapshot()["runs"][0]
                        if run["status"] == "success":
                            break
                        time.sleep(0.01)
                    self.assertEqual(run["status"], "success")
                    self.assertEqual(run.get("rate_limit_reached", False), enabled)
                finally:
                    backend.close()

                reopened = Backend(workspace, state, providers)
                try:
                    self.assertNotIn("rate_limit_reached", reopened.snapshot()["runs"][0])
                finally:
                    reopened.close()
