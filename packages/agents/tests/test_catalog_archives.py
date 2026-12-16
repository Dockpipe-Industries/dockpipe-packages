"""Exercise archive qualification failures without unpacking or running payloads."""

from io import BytesIO
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from catalog_archives import RUNTIME, catalog_sources, check_archive, check_store


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.archive = self.store / "chat.tar.gz"
        self.sources = catalog_sources({"agents.chat"})
        self.root = "workflows/agents.chat"
        source = self.sources[self.root]
        self.files = {name: (source / name).read_bytes() for name in ("config.yml", "launch.sh", "package.yml")}
        self.files["package.yml"] = self.files["package.yml"].replace(
            b"requires_resolvers: [dockpipe.agents]", b"requires_resolvers:\n    - dockpipe.agents",
        )
        self.files[RUNTIME] = json.dumps({
            "workflow_name": "agents.chat",
            "package_name": "agents.chat",
            "security": {"network": {"mode": "offline"}},
        }).encode()

    def write_archive(self, entries):
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, data in entries:
                member = tarfile.TarInfo(f"{self.root}/{name}")
                member.size = len(data)
                archive.addfile(member, BytesIO(data))

    def test_rejects_extra_payloads_and_replaced_source(self):
        for name, data, reason in (
            ("provider", b"executable", "Unexpected archive member"),
            ("assets/cache.json", b"{}", "Unexpected archive member"),
            ("launch.sh", b"replaced", "differs from source"),
            ("config.yml", b"binary\0payload", "Binary payload"),
            ("package.yml", self.files["package.yml"].replace(b"Apache-2.0", b"other"), "license"),
            (RUNTIME, self.files[RUNTIME].replace(b"offline", b"online"), "offline"),
            (RUNTIME, self.files[RUNTIME].replace(b"agents.chat", b"agents.other"), "runtime identity"),
        ):
            with self.subTest(name=name, reason=reason):
                self.write_archive({**self.files, name: data}.items())
                with self.assertRaisesRegex(ValueError, reason):
                    check_archive(self.archive, self.sources)

    def test_rejects_duplicate_files_missing_files_and_incomplete_stores(self):
        entries = list(self.files.items())
        self.write_archive(entries + entries[:1])
        with self.assertRaisesRegex(ValueError, "duplicate member"):
            check_archive(self.archive, self.sources)

        self.write_archive(entries[:-1])
        with self.assertRaisesRegex(ValueError, "Missing archive members"):
            check_archive(self.archive, self.sources)

        self.write_archive(entries)
        self.assertEqual(check_archive(self.archive, self.sources), (self.root, 4))
        with self.assertRaisesRegex(ValueError, "Missing packages"):
            check_store(self.store, {"agents.chat"})
