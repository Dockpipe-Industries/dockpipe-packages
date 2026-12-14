"""Offline inventory and schema-drift regression checks without a Codex dependency."""

import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

PARITY_ROOT = Path(__file__).resolve().parents[1] / "parity"
spec = importlib.util.spec_from_file_location("agents_parity_check", PARITY_ROOT / "check.py")
parity = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = parity
spec.loader.exec_module(parity)


class ParityTests(unittest.TestCase):
    def make_schema(self, directory, extra_method=None, include_initialize=True, definition_type="string"):
        """Create a tiny synthetic union to test detection, not a vendor schema copy."""
        for filename in parity.SCHEMA_FILES:
            names = ["initialize"] if include_initialize else ["other"]
            if extra_method:
                names.append(extra_method)
            branches = [
                {"properties": {"method": {"enum": [method]}}}
                for method in names
            ]
            document = {
                "oneOf": branches,
                "definitions": {"Example": {"type": definition_type}},
            }
            (directory / filename).parent.mkdir(exist_ok=True)
            (directory / filename).write_text(json.dumps(document), encoding="utf-8")

    def baseline(self, snapshot):
        return {
            "reference": {"codex_version": "fixture-1"},
            "schema": {
                name: {"sha256": snapshot.digests[name], "methods": list(snapshot.methods[name])}
                for name in parity.SCHEMA_FILES
            },
        }

    def test_review_inventory_has_complete_protocol_and_existing_source_evidence(self):
        inventory = parity.load_inventory()
        self.assertEqual(parity.check_evidence(inventory), [])
        self.assertEqual(inventory["reference"]["native_ui_parity"], "unqualified")
        self.assertEqual({row["surface"] for row in inventory["workflows"]}, {"desktop", "cli"})
        for row in inventory["protocol"] + inventory["workflows"]:
            if row["status"] == "implemented":
                self.assertTrue(row["anchors"], row["id"])

    def test_partial_workflows_preserve_local_test_evidence_and_open_gaps(self):
        inventory = parity.load_inventory()
        workflows = {row["id"]: row for row in inventory["workflows"]}
        for name in ("desktop:tools-terminal", "desktop:files-diffs", "desktop:subagents", "cli:diff-apply"):
            with self.subTest(workflow=name):
                row = workflows[name]
                self.assertTrue(row["supported_route"])
                self.assertEqual(row["status"], "missing")
                self.assertTrue(row["follow_up"])
                self.assertTrue(any(
                    anchor["path"].startswith("packages/agents/tests/")
                    and anchor.get("symbol", "").startswith("test_")
                    for anchor in row["anchors"]
                ))

    def test_report_separates_declarations_from_native_evidence(self):
        inventory = parity.load_inventory()
        report = parity.qualification_report(inventory, schema_checked=False)
        self.assertFalse(report["schema_checked"])
        self.assertEqual(report["reference"]["native_ui_parity"], "unqualified")
        rows = report["protocol"] + report["workflows"]
        self.assertEqual(report["native_evidence_counts"], {"pending": len(rows)})
        for surface in ("protocol", "desktop", "cli"):
            selected = [row for row in rows if row["surface"] == surface]
            self.assertEqual(sum(report["source_status_counts"][surface].values()), len(selected))
            self.assertTrue(all(row["owner"] and row["test"] for row in selected))
        for provider in ("codex", "claude"):
            entry = report["declared_providers"][provider]
            source = (parity.REPOSITORY_ROOT / entry["path"]).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(source).hexdigest())
            self.assertEqual(entry["capabilities"], sorted(json.loads(source)["capabilities"]))
            self.assertNotIn("command", entry)
            self.assertNotIn("archive", entry)

        codex = report["declared_providers"]["codex"]
        self.assertEqual(codex["default_effort"], "high")
        self.assertEqual(codex["read_only_tools"], "workspace_read")
        self.assertEqual(codex["fork_recovery_requires"], ["go", "python3"])
        self.assertNotIn("reasoning_efforts", codex)
        claude = report["declared_providers"]["claude"]
        self.assertEqual(claude["reasoning_efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(claude["requires"], ["claude", "python3"])
        self.assertEqual(claude["read_only_tools"], "disabled")
        self.assertNotIn("default_effort", claude)

    def write_resolver(self, directory, package, contents, copies=1, linked=False):
        archive = directory / f"dockpipe-resolver-{package}-0.1.0.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            for _ in range(copies):
                member = tarfile.TarInfo(f"resolvers/{package}/assets/agents-provider.json")
                if linked:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "other.json"
                    bundle.addfile(member)
                else:
                    member.size = len(contents)
                    bundle.addfile(member, io.BytesIO(contents))
        return archive

    def test_report_verifies_both_packaged_descriptors_and_records_archive_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            inventory = parity.load_inventory()
            source = parity.qualification_report(inventory, schema_checked=False)
            expected = {}
            for provider, descriptor in source["declared_providers"].items():
                path = parity.REPOSITORY_ROOT / descriptor["path"]
                archive = self.write_resolver(directory, path.parents[1].name, path.read_bytes())
                expected[provider] = {"name": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
            report = parity.qualification_report(inventory, schema_checked=False, resolver_dir=directory)
            for provider, descriptor in report["declared_providers"].items():
                self.assertEqual(descriptor["archive"], expected[provider])

            claude = directory / expected["claude"]["name"]
            claude.rename(directory / "dockpipe-resolver-other-0.1.0.tar.gz")
            with self.assertRaisesRegex(ValueError, "Expected one claude-cli"):
                parity.qualification_report(inventory, schema_checked=False, resolver_dir=directory)

    def test_packaged_descriptor_requires_exactly_one_regular_matching_member(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            cases = (
                (0, False, b"{}"),
                (2, False, b"{}"),
                (1, True, b""),
                (1, False, b"[]"),
            )
            for copies, linked, contents in cases:
                with self.subTest(copies=copies, linked=linked, contents=contents):
                    self.write_resolver(directory, "claude-cli", contents, copies, linked)
                    with self.assertRaises(ValueError):
                        parity.check_packaged_descriptor(directory, "claude-cli", b"{}")
            (directory / "dockpipe-resolver-claude-cli-0.2.0.tar.gz").touch()
            with self.assertRaisesRegex(ValueError, "found 2"):
                parity.check_packaged_descriptor(directory, "claude-cli", b"{}")

    def test_report_rejects_ambiguous_capability_declarations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "packages/codex-app-server/resolvers/codex-app-server/assets/agents-provider.json"
            path.parent.mkdir(parents=True)
            descriptor = {"id": "codex", "v": 1, "capabilities": ["resume", "resume"]}
            path.write_text(json.dumps(descriptor), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid capabilities"):
                parity.qualification_report(parity.load_inventory(), schema_checked=False, repository_root=root)

    def test_missing_anchor_and_unverified_native_claim_fail_the_checker(self):
        inventory = parity.load_inventory()
        row = next(item for item in inventory["protocol"] if item["status"] == "implemented")
        row["anchors"] = []
        inventory["reference"]["native_ui_parity"] = "verified"
        errors = parity.check_evidence(inventory)
        self.assertIn(f"{row['id']}: implemented route has no source anchor", errors)
        self.assertIn("Native parity requires a reviewed qualification artifact", errors)

    def test_experimental_notifications_cannot_be_claimed_as_stable(self):
        inventory = parity.load_inventory()
        notification = next(
            row for row in inventory["protocol"]
            if row["id"] == "ServerNotification:thread/settings/updated"
        )
        notification["status"] = "implemented"
        self.assertIn(
            "ServerNotification:thread/settings/updated: experimental notification requires version-gated status",
            parity.check_notification_gates(inventory),
        )

    def test_one_shot_file_search_does_not_qualify_session_notifications(self):
        inventory = parity.load_inventory()
        rows = {row["id"]: row for row in inventory["protocol"]}
        self.assertEqual(rows["ClientRequest:fuzzyFileSearch"]["status"], "implemented")
        for operation in ("sessionUpdated", "sessionCompleted"):
            key = f"ServerNotification:fuzzyFileSearch/{operation}"
            self.assertEqual(rows[key]["status"], "version-gated")
            rows[key]["status"] = "implemented"
            self.assertIn(
                f"{key}: experimental session requires version-gated status",
                parity.check_notification_gates(inventory),
            )

    def test_codex_upgrade_requires_notification_gate_review(self):
        inventory = parity.load_inventory()
        inventory["reference"]["codex_version"] = "future"
        self.assertIn(
            "Review experimental notification gates for this Codex version",
            parity.check_notification_gates(inventory),
        )

    def test_method_and_parameter_warnings_require_gates_even_after_digest_update(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            filename = "ClientRequest.json"
            path = directory / filename
            document = json.loads(path.read_text(encoding="utf-8"))
            branch = document["oneOf"][0]
            branch["properties"]["params"] = {"$ref": "#/definitions/Example"}
            for location, label in (
                (branch, "Deprecated: use another method"),
                (document["definitions"]["Example"], "EXPERIMENTAL - limited support"),
                (branch["properties"]["params"], "Experimental. Preview"),
            ):
                with self.subTest(label=label):
                    location["description"] = label
                    path.write_text(json.dumps(document), encoding="utf-8")
                    snapshot = parity.SchemaSnapshot.read(directory)
                    baseline = self.baseline(snapshot)
                    row = {"schema_file": filename, "operation": "initialize", "status": "missing"}
                    baseline["protocol"] = [row]
                    for status in ("missing", "implemented"):
                        row["status"] = status
                        changes = parity.compare_schema(snapshot, baseline, "fixture-1")
                        self.assertEqual(changes, ["ClientRequest.json: initialize requires version-gated status"])
                    row["status"] = "version-gated"
                    self.assertEqual(parity.compare_schema(snapshot, baseline, "fixture-1"), [])
                    del location["description"]

    def test_malformed_parameter_schema_cannot_hide_a_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            path = directory / "ClientRequest.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            for params in (None, {"$ref": 7}, {"description": []}):
                with self.subTest(params=params):
                    document["oneOf"][0]["properties"]["params"] = params
                    path.write_text(json.dumps(document), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "Invalid method"):
                        parity.SchemaSnapshot.read(directory)

    def test_nested_field_warning_does_not_gate_stable_method(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            path = directory / "ClientRequest.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            branch = document["oneOf"][0]
            branch["description"] = "List experimental features."
            branch["properties"]["params"] = {"$ref": "#/definitions/Example"}
            document["definitions"]["Example"] = {
                "type": "object",
                "properties": {"option": {"description": "DEPRECATED: optional field"}},
            }
            path.write_text(json.dumps(document), encoding="utf-8")
            snapshot = parity.SchemaSnapshot.read(directory)
            self.assertEqual(parity.compare_schema(snapshot, self.baseline(snapshot), "fixture-1"), [])

    def test_identical_schema_and_version_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            snapshot = parity.SchemaSnapshot.read(directory)
            self.assertEqual(parity.compare_schema(snapshot, self.baseline(snapshot), "fixture-1"), [])

    def test_added_removed_and_version_changes_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            baseline = self.baseline(parity.SchemaSnapshot.read(directory))
            self.make_schema(directory, extra_method="new/operation", include_initialize=False)
            changes = parity.compare_schema(parity.SchemaSnapshot.read(directory), baseline, "fixture-2")
            self.assertTrue(any("added new/operation" in change for change in changes))
            self.assertTrue(any("removed initialize" in change for change in changes))
            self.assertTrue(any("version differs" in change for change in changes))

    def test_parameter_definition_drift_fails_without_method_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            baseline = self.baseline(parity.SchemaSnapshot.read(directory))
            self.make_schema(directory, definition_type="integer")
            changes = parity.compare_schema(parity.SchemaSnapshot.read(directory), baseline, "fixture-1")
            self.assertEqual(len(changes), len(parity.SCHEMA_FILES))
            self.assertTrue(all("schema structure changed" in change for change in changes))

    def test_response_only_change_is_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory)
            baseline = self.baseline(parity.SchemaSnapshot.read(directory))
            for filename in parity.RESPONSE_FILES:
                with self.subTest(filename=filename):
                    path = directory / filename
                    original = path.read_bytes()
                    path.write_text('{"type":"integer"}', encoding="utf-8")
                    snapshot = parity.SchemaSnapshot.read(directory)
                    changes = parity.compare_schema(snapshot, baseline, "fixture-1")
                    self.assertEqual(changes, [f"{filename}: schema structure changed"])
                    path.write_bytes(original)

    def test_duplicate_and_malformed_methods_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.make_schema(directory, extra_method="initialize")
            with self.assertRaisesRegex(ValueError, "Duplicate methods"):
                parity.SchemaSnapshot.read(directory)
            (directory / "ClientRequest.json").write_text(json.dumps({"oneOf": []}))
            with self.assertRaisesRegex(ValueError, "Missing method union"):
                parity.SchemaSnapshot.read(directory)

    def test_inventory_cannot_drop_a_method_or_claim_native_evidence(self):
        inventory = copy.deepcopy(parity.load_inventory())
        inventory["protocol"].pop()
        inventory["workflows"][0]["native_evidence"] = "passed without evidence"
        errors = parity.check_evidence(inventory)
        self.assertTrue(any("cover the reviewed schema" in error for error in errors))
        self.assertTrue(any("native evidence requires" in error for error in errors))

    def test_removed_ui_symbol_invalidates_source_route(self):
        inventory = copy.deepcopy(parity.load_inventory())
        inventory["workflows"][0]["anchors"][0]["symbol"] = "nonexistent_ui_operation"
        errors = parity.check_evidence(inventory)
        self.assertTrue(any("missing symbol nonexistent_ui_operation" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
