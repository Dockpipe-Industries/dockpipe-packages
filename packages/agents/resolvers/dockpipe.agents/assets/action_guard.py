"""Own one Linux native thread mutation and account for orphaned descendants."""

import ctypes
import os
import signal
import subprocess
import sys


PR_SET_CHILD_SUBREAPER = 36
UNCONFIRMED_EXIT = 1


def adopt_descendants():
    # Run in a dedicated process so no other chat or inspection can be
    # mistaken for part of the adapter's process tree.
    try:
        prctl = ctypes.CDLL(None).prctl
        prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
        prctl.restype = ctypes.c_int
        return prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (AttributeError, OSError):
        return False


def descendants_finished():
    # The direct child has been reaped. Any live branch must still have an
    # ancestor parented to this subreaper, even across process group changes.
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        except OSError:
            return False
        if pid == 0:
            return False


def main():
    # Do not inherit automatic child reaping from the desktop launcher.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    tracking = adopt_descendants()
    try:
        result = subprocess.run([sys.executable, "-I", "-B", sys.argv[1]], check=False)
    except OSError:
        return UNCONFIRMED_EXIT
    if not tracking or result.returncode != 0 or not descendants_finished():
        return UNCONFIRMED_EXIT
    return 0


if __name__ == "__main__":
    sys.exit(main())
