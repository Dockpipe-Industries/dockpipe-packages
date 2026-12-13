"""Verify a provider cannot settle a mutation by handing it to another process."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from action_guard import adopt_descendants, descendants_finished, main


@unittest.skipUnless(sys.platform == "linux", "Linux subreaper")
class ActionGuardTests(unittest.TestCase):
    def test_detached_grandchild_prevents_confirmation_after_clean_adapter_exit(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = root / "adapter.py"
            adapter.write_text("""import os
from pathlib import Path
import subprocess
import sys

if os.fork() == 0:
    subprocess.Popen(
        [sys.executable, "-I", "-B", "work.py"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os._exit(0)
os.wait()
Path("adapter-finished").touch()
""", encoding="utf-8")
            (root / "work.py").write_text("""from pathlib import Path
import time

deadline = time.monotonic() + 8
while not Path("release").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path("finished").touch()
""", encoding="utf-8")
            try:
                guard = subprocess.run(
                    [sys.executable, "-I", "-B", str(ASSETS / "action_guard.py"), str(adapter)],
                    cwd=root, timeout=5, check=False,
                )
                self.assertTrue((root / "adapter-finished").exists())
                self.assertFalse((root / "finished").exists())
                self.assertNotEqual(guard.returncode, 0)
            finally:
                (root / "release").touch()
                deadline = time.monotonic() + 3
                while not (root / "finished").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((root / "finished").exists())

    def test_unavailable_tracking_cannot_confirm_an_adapter_exit(self):
        with patch("action_guard.ctypes.CDLL", side_effect=OSError):
            self.assertFalse(adopt_descendants())
        with (
            patch("action_guard.adopt_descendants", return_value=False),
            patch("action_guard.sys.argv", ["guard", "fixture.py"]),
            patch("action_guard.subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
        ):
            self.assertNotEqual(main(), 0)

    def test_reap_exited_children_and_require_no_remaining_children(self):
        with patch("action_guard.os.waitpid", side_effect=[(12, 0), (17, 0), ChildProcessError()]):
            self.assertTrue(descendants_finished())
        with patch("action_guard.os.waitpid", side_effect=[(12, 0), (0, 0)]):
            self.assertFalse(descendants_finished())
        with patch("action_guard.os.waitpid", side_effect=OSError):
            self.assertFalse(descendants_finished())
