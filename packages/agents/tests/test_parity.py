"""Offline inventory and schema-drift regression checks without a Codex dependency."""

import copy
import importlib.util
import json
from pathlib import Path
import sys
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
