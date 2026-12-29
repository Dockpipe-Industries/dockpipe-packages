"""Check both upload workflows without requiring cloud credentials or resolvers."""
from pathlib import Path
import unittest


class WranglerDependencyTest(unittest.TestCase):
    def test_windows_requires_a_runnable_wrangler(self):
        root = Path(__file__).resolve().parents[1] / "resolvers" / "r2"
        for name in ("dockpipe.cloudflare.r2upload", "secretstore-r2-publish-test"):
            with self.subTest(workflow=name):
                config = (root / name / "config.yml").read_text(encoding="utf-8")
                dependency = config.split("    - id: wrangler\n", 1)[1].split("\n\n", 1)[0]
                self.assertIn("command: wrangler", dependency)
                self.assertIn("wrangler --version", dependency)
                self.assertNotIn("winget install OpenJS.NodeJS", dependency)
                self.assertIn("npm install -g wrangler", dependency)
                self.assertIn("npm install --global wrangler", dependency)
