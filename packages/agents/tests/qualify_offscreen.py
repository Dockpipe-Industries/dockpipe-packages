"""Run Linux qualification with the same isolated imports as the installed fixtures."""

from pathlib import Path
import sys
import unittest


def main():
    if sys.platform != "linux":
        sys.exit("Agents offscreen qualification requires Linux.")
    try:
        import PySide6
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
    except ImportError as error:
        sys.exit(f"Agents offscreen qualification requires PySide6 Essentials 6.8+ in isolated Python. {error}")

    if PySide6.__version_info__[:2] < (6, 8):
        sys.exit("Agents offscreen qualification requires PySide6 Essentials 6.8+.")
    print(f"Agents offscreen qualification with PySide6 {PySide6.__version__}", flush=True)
    tests = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent))
    result = unittest.TextTestRunner().run(tests)
    if not result.wasSuccessful():
        sys.exit(1)
    if not result.testsRun or result.skipped:
        for test, reason in result.skipped:
            print(f"Skipped {test.id()} because {reason}", file=sys.stderr)
        sys.exit("Agents offscreen qualification requires all tests to run.")


if __name__ == "__main__":
    main()
