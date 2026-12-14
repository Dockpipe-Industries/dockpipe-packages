"""Offline schema drift and evidence-reference checks for the Agents inventory."""

import argparse
import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys

RESPONSE_FILES = (
    "v2/ModelListResponse.json",
    "v2/ThreadStartResponse.json",
    "v2/ThreadListResponse.json",
    "v2/ThreadReadResponse.json",
    "v2/ThreadForkResponse.json",
    "FuzzyFileSearchResponse.json",
)
SCHEMA_FILES = RESPONSE_FILES + (
    "ClientRequest.json",
    "ServerRequest.json",
    "ClientNotification.json",
    "ServerNotification.json",
)
PARITY_ROOT = Path(__file__).resolve().parent
REPOSITORY_ROOT = PARITY_ROOT.parents[2]

# The default schema also lists experimental server notifications. See the
# pinned protocol declarations linked from README.md before updating this set.
EXPERIMENTAL_NOTIFICATION_VERSION = "0.144.1"
EXPERIMENTAL_NOTIFICATIONS = {
    "process/exited",
    "process/outputDelta",
    "thread/realtime/closed",
    "thread/realtime/error",
    "thread/realtime/itemAdded",
    "thread/realtime/outputAudio/delta",
    "thread/realtime/sdp",
    "thread/realtime/started",
    "thread/realtime/transcript/delta",
    "thread/realtime/transcript/done",
    "thread/settings/updated",
    "turn/moderationMetadata",
}


def has_method_warning(branch, document):
    """Inspect only method and parameter type labels, never optional field labels."""
    params = branch["properties"].get("params", {})
    if not isinstance(params, dict) or not isinstance(params.get("$ref", ""), str):
        raise ValueError("Invalid method parameter schema")
    sources = [branch, params]
    reference = params.get("$ref", "")
    if reference.startswith("#/definitions/"):
        name = reference.removeprefix("#/definitions/")
        sources.append(document["definitions"][name])
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("description", ""), str):
            raise ValueError("Invalid method or parameter description")
        description = source.get("description", "")
        if re.match(r"(experimental|deprecated)\b", description.lstrip(), re.IGNORECASE):
            return True
    return False


@dataclass(frozen=True)
class SchemaSnapshot:
    """Digests and operation names only; no vendor schema payload is retained."""

    digests: dict[str, str]
    methods: dict[str, tuple[str, ...]]
    warned_methods: frozenset[tuple[str, str]]

    @classmethod
    def read(cls, directory: Path):
        """Read a previously generated, nonexperimental App Server schema directory."""
        digests = {}
        methods = {}
        warned_methods = set()
        for filename in SCHEMA_FILES:
            document = json.loads((directory / filename).read_text(encoding="utf-8"))
            canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            digests[filename] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if filename in RESPONSE_FILES:
                methods[filename] = ()
                continue
            branches = document.get("oneOf")
            if not isinstance(branches, list) or not branches:
                raise ValueError(f"Missing method union in {filename}")
            names = []
            for branch in branches:
                method = branch["properties"]["method"]
                values = method.get("enum", [method.get("const")])
                if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
                    raise ValueError(f"Invalid method declaration in {filename}")
                names.append(values[0])
                if has_method_warning(branch, document):
                    warned_methods.add((filename, values[0]))
            if len(names) != len(set(names)):
                raise ValueError(f"Duplicate methods in {filename}")
            methods[filename] = tuple(sorted(names))
        return cls(digests, methods, frozenset(warned_methods))


def load_inventory():
    """Load the authored review inventory, independently of installed CLI state."""
    inventory = json.loads((PARITY_ROOT / "inventory.json").read_text(encoding="utf-8"))
    for group in ("protocol", "workflows"):
        shared = inventory["defaults"][group]
        inventory[group] = [{**shared, **row} for row in inventory[group]]
    return inventory


def compare_schema(snapshot: SchemaSnapshot, baseline, version: str):
    """Report additive, removed, structural and version drift without updating pins."""
    differences = []
    if version != baseline["reference"]["codex_version"]:
        differences.append("Codex version differs from reviewed reference")
    for filename in SCHEMA_FILES:
        expected = baseline["schema"][filename]
        previous = set(expected["methods"])
        actual = set(snapshot.methods[filename])
        for method in sorted(actual - previous):
            differences.append(f"{filename}: added {method}")
        for method in sorted(previous - actual):
            differences.append(f"{filename}: removed {method}")
        if snapshot.digests[filename] != expected["sha256"]:
            differences.append(f"{filename}: schema structure changed")
    gated = {
        (row["schema_file"], row["operation"])
        for row in baseline.get("protocol", [])
        if row["status"] == "version-gated"
    }
    for filename, method in sorted(snapshot.warned_methods - gated):
        differences.append(f"{filename}: {method} requires version-gated status")
    return differences


def check_notification_gates(inventory):
    """Keep the reviewed runtime gates independent of the generated method union."""
    if inventory["reference"]["codex_version"] != EXPERIMENTAL_NOTIFICATION_VERSION:
        return ["Review experimental notification gates for this Codex version"]
    notifications = {
        row["operation"]: row["status"]
        for row in inventory["protocol"]
        if row["schema_file"] == "ServerNotification.json"
    }
    return [
        f"ServerNotification:{method}: experimental notification requires version-gated status"
        for method in sorted(EXPERIMENTAL_NOTIFICATIONS)
        if notifications.get(method) != "version-gated"
    ]


def check_evidence(inventory, repository_root=REPOSITORY_ROOT):
    """Verify source anchors still exist; presence never proves runtime behavior."""
    errors = check_notification_gates(inventory)
    statuses = {"implemented", "missing", "version-gated", "unavailable-upstream"}
    keys = set()
    for row in inventory["protocol"] + inventory["workflows"]:
        key = row["id"]
        if key in keys:
            errors.append(f"Duplicate inventory identity: {key}")
        keys.add(key)
        for field in ("owner", "operation", "ui", "test", "source", "version", "limitation"):
            if not row.get(field):
                errors.append(f"{key}: missing {field}")
        if row["status"] not in statuses:
            errors.append(f"{key}: invalid status")
        if row.get("native_evidence") != "pending":
            errors.append(f"{key}: native evidence requires a reviewed artifact")
        if row["status"] != "implemented" and not row.get("follow_up"):
            errors.append(f"{key}: missing follow-up")
        for evidence in row.get("anchors", []):
            path = (repository_root / evidence["path"]).resolve()
            if not path.is_relative_to(repository_root.resolve()) or not path.is_file():
                errors.append(f"{key}: missing source {evidence['path']}")
                continue
            content = path.read_text(encoding="utf-8")
            if "symbol" in evidence:
                tree = ast.parse(content)
                symbols = {
                    node.name for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                }
                if evidence["symbol"] not in symbols:
                    errors.append(f"{key}: missing symbol {evidence['symbol']}")
            if "literal" in evidence and evidence["literal"] not in content:
                errors.append(f"{key}: missing literal {evidence['literal']}")
    protocol = {(row["schema_file"], row["operation"]) for row in inventory["protocol"]}
    expected = {
        (filename, method)
        for filename, value in inventory["schema"].items()
        for method in value["methods"]
    }
    if protocol != expected or len(protocol) != len(inventory["protocol"]):
        errors.append("Protocol inventory does not cover the reviewed schema exactly")
    return errors


def main():
    """Check local evidence and optionally compare an explicit generated schema pin."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema-dir", type=Path)
    parser.add_argument("--codex-version")
    arguments = parser.parse_args()
    if bool(arguments.schema_dir) != bool(arguments.codex_version):
        parser.error("--schema-dir and --codex-version must be supplied together")
    inventory = load_inventory()
    errors = check_evidence(inventory)
    if arguments.schema_dir:
        try:
            snapshot = SchemaSnapshot.read(arguments.schema_dir)
            errors.extend(compare_schema(snapshot, inventory, arguments.codex_version))
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"Cannot inspect schema: {error}")
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("Inventory references passed; native UI parity remains unqualified.")
    if not arguments.schema_dir:
        print("Schema drift check not requested; provide an explicit schema directory and version.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
