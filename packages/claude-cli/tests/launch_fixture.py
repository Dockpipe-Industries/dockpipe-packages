"""Launch the fake CLI via the current interpreter, including on Windows."""

from pathlib import Path
import sys


tests = Path(__file__).resolve().parent
sys.path.insert(0, str(tests.parent / "resolvers/claude-cli/assets"))
from adapter import main


if __name__ == "__main__":
    main([sys.executable, str(tests / "fake_claude.py")])
