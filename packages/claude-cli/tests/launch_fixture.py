"""Launch the fake CLI via the current interpreter, including on Windows."""

import os
from pathlib import Path
import sys


tests = Path(__file__).resolve().parent
sys.path.insert(0, str(tests.parent / "resolvers/claude-cli/assets"))
import adapter


if __name__ == "__main__":
    if "FAKE_CLAUDE_TURN_SECONDS" in os.environ:
        adapter.TURN_SECONDS = float(os.environ["FAKE_CLAUDE_TURN_SECONDS"])
    sys.exit(adapter.main([sys.executable, str(tests / "fake_claude.py")]))
