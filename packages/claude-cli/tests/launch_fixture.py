"""Launch the fake CLI via the current interpreter, including on Windows."""

import os
from pathlib import Path
import sys


tests = Path(__file__).resolve().parent
sys.path.insert(0, str(tests.parent / "resolvers/claude-cli/assets"))
import adapter


def observe_blocked_delta(marker):
    """Signal only after the adapter actually tries to write a provider delta."""
    write = os.write

    def observed_write(fd, data):
        if fd != sys.stdout.fileno() or not bytes(data[:64]).startswith(b'{"type": "delta"'):
            return write(fd, data)
        os.set_blocking(fd, False)
        try:
            return write(fd, data)
        except BlockingIOError:
            marker.touch()
        finally:
            os.set_blocking(fd, True)
        return write(fd, data)

    adapter.os.write = observed_write


if __name__ == "__main__":
    if "FAKE_CLAUDE_BLOCKED_DELTA" in os.environ:
        observe_blocked_delta(Path(os.environ["FAKE_CLAUDE_BLOCKED_DELTA"]))
    if "FAKE_CLAUDE_TURN_SECONDS" in os.environ:
        adapter.TURN_SECONDS = float(os.environ["FAKE_CLAUDE_TURN_SECONDS"])
    sys.exit(adapter.main([sys.executable, str(tests / "fake_claude.py")]))
