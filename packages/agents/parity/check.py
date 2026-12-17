"""Offline schema drift and evidence-reference checks for the Agents inventory."""

import argparse
import ast
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

METHOD_FILES = (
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
# These notifications have stable declarations but need an experimental
# session start request. The one-shot search never creates a session.
SESSION_SEARCH_NOTIFICATIONS = {
    "fuzzyFileSearch/sessionUpdated",
    "fuzzyFileSearch/sessionCompleted",
}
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


def schema_files(directory: Path):
    """Inspect the generator's root and version folders without following links."""
    files = set(METHOD_FILES)
    folders = [directory]
    for entry in directory.iterdir():
        if re.fullmatch(r"v[0-9]+", entry.name):
            if entry.is_symlink() or not entry.is_dir():
                raise ValueError(f"Invalid schema directory: {entry.name}")
            folders.append(entry)
    for folder in folders:
        for entry in folder.iterdir():
            if entry.name.endswith("Response.json"):
                files.add(entry.relative_to(directory).as_posix())
    for filename in sorted(files):
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected regular schema file: {filename}")
        yield filename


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
        for filename in schema_files(directory):
            document = json.loads((directory / filename).read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"Expected schema object in {filename}")
            canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            digests[filename] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if filename not in METHOD_FILES:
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
    pins = baseline["schema"]
    for filename in sorted(snapshot.digests.keys() - pins.keys()):
        differences.append(f"{filename}: added schema file")
    for filename in sorted(pins.keys() - snapshot.digests.keys()):
        differences.append(f"{filename}: removed schema file")
    for filename in sorted(pins.keys() & snapshot.digests.keys()):
        expected = pins[filename]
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
    errors = [
        f"ServerNotification:{method}: experimental notification requires version-gated status"
        for method in sorted(EXPERIMENTAL_NOTIFICATIONS)
        if notifications.get(method) != "version-gated"
    ]
    for method in sorted(SESSION_SEARCH_NOTIFICATIONS):
        if notifications.get(method) != "version-gated":
            errors.append(f"ServerNotification:{method}: experimental session requires version-gated status")
    return errors


def native_checks(workflows, readme):
    """Match each desktop and CLI workflow to one manual acceptance check."""
    section = readme.partition("## Native acceptance matrix\n")[2].split("\n## ", 1)[0]
    table = section.partition("| Workflow IDs |")[2].splitlines()
    checks = {}
    for line in table[2:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.rstrip()[1:].removesuffix("|").split("|")]
        if len(cells) != 3 or not all(cells):
            raise ValueError(f"Incomplete native acceptance check: {line}")
        names, steps, failure_cases = cells
        for name in names.split(","):
            name = name.strip()
            if name in checks:
                raise ValueError(f"Duplicate native acceptance check: {name}")
            checks[name] = {"steps": steps, "failure_cases": failure_cases}

    expected = {row["id"].partition(":")[2] for row in workflows}
    if expected != checks.keys() or len(expected) != len(workflows):
        raise ValueError(
            f"Native matrix mismatch: missing {sorted(expected - checks.keys())}, "
            f"unexpected {sorted(checks.keys() - expected)}. Workflow names must be unique."
        )
    return checks


def workflow_checks(inventory, repository_root):
    readme = repository_root / "packages/agents/parity/README.md"
    return native_checks(inventory["workflows"], readme.read_text(encoding="utf-8"))


def valid_source_anchor(anchor):
    """Require a source path and one specific lookup within that file."""
    if not isinstance(anchor, dict):
        return False
    if set(anchor) not in ({"path", "literal"}, {"path", "symbol"}):
        return False
    if not all(isinstance(value, str) and value.strip() for value in anchor.values()):
        return False
    return "symbol" not in anchor or anchor["path"].endswith(".py")


def check_evidence(inventory, repository_root=REPOSITORY_ROOT):
    """Verify source anchors still exist; presence never proves runtime behavior."""
    errors = check_notification_gates(inventory)
    try:
        workflow_checks(inventory, repository_root)
    except (ValueError, OSError) as error:
        errors.append(str(error))
    for row in inventory["workflows"]:
        key = row["id"]
        name = key.partition(":")[2]
        if row.get("test") != f"README.md native matrix: {name}":
            errors.append(f"{key}: incorrect native matrix reference")
        if "portable_test" in row:
            filename = row["portable_test"]
            if not isinstance(filename, str) or not filename.strip():
                errors.append(f"{key}: invalid portable test reference")
                continue
            path = (repository_root / filename).resolve()
            if not path.is_relative_to(repository_root.resolve()) or not path.is_file():
                errors.append(f"{key}: missing portable test {row['portable_test']}")
    if inventory["reference"].get("native_ui_parity") != "unqualified":
        errors.append("Native parity requires a reviewed qualification artifact")
    statuses = {"implemented", "missing", "version-gated", "unavailable-upstream"}
    workflow_ids = {workflow["id"] for workflow in inventory["workflows"]}
    for row in inventory["protocol"]:
        direction = row["schema_file"].removesuffix(".json")
        if row["id"] != f"{direction}:{row['operation']}":
            errors.append(f"{row['id']}: mismatched protocol identity")
        workflow = row.get("review_workflow")
        if not isinstance(workflow, str) or workflow not in workflow_ids:
            errors.append(f"{row['id']}: invalid review workflow")
    keys = set()
    source_symbols = {}
    for row in inventory["protocol"] + inventory["workflows"]:
        key = row["id"]
        if key in keys:
            errors.append(f"Duplicate inventory identity: {key}")
        keys.add(key)
        surface = row.get("surface")
        if surface not in ("protocol", "desktop", "cli"):
            errors.append(f"{key}: invalid inventory surface")
        elif surface == "protocol" and "schema_file" not in row:
            errors.append(f"{key}: expected a protocol schema")
        elif surface != "protocol" and not key.startswith(f"{surface}:"):
            errors.append(f"{key}: mismatched workflow surface")
        for field in ("owner", "operation", "ui", "test", "source", "version", "limitation"):
            if not row.get(field):
                errors.append(f"{key}: missing {field}")
        if row["status"] not in statuses:
            errors.append(f"{key}: invalid status")
        if row.get("native_evidence") != "pending":
            errors.append(f"{key}: native evidence requires a reviewed artifact")
        if row["status"] != "implemented" and not row.get("follow_up"):
            errors.append(f"{key}: missing follow-up")
        if row["status"] == "implemented" and not row.get("anchors"):
            errors.append(f"{key}: implemented route has no source anchor")
        for evidence in row.get("anchors", []):
            if not valid_source_anchor(evidence):
                errors.append(f"{key}: invalid source anchor")
                continue
            path = (repository_root / evidence["path"]).resolve()
            if not path.is_relative_to(repository_root.resolve()) or not path.is_file():
                errors.append(f"{key}: missing source {evidence['path']}")
                continue
            if "symbol" in evidence:
                if path not in source_symbols:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                    source_symbols[path] = {
                        node.name for node in ast.walk(tree)
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    }
                if evidence["symbol"] not in source_symbols[path]:
                    errors.append(f"{key}: missing symbol {evidence['symbol']}")
            if "literal" in evidence and evidence["literal"] not in path.read_text(encoding="utf-8"):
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


def check_packaged_descriptor(directory, package, contents):
    """Read the declared resolver member without extracting files or invoking an adapter."""
    archives = list(directory.glob(f"dockpipe-resolver-{package}-*.tar.gz"))
    if len(archives) != 1:
        raise ValueError(f"Expected one {package} resolver archive, found {len(archives)}")
    archive = archives[0]
    expected = f"resolvers/{package}/assets/agents-provider.json"
    found = False
    with archive.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r|gz") as bundle:
            for member in bundle:
                if Path(member.name).name != "agents-provider.json":
                    continue
                if found or member.name != expected or not member.isfile():
                    raise ValueError(f"Ambiguous or invalid provider metadata in {archive.name}")
                if member.size != len(contents) or bundle.extractfile(member).read() != contents:
                    raise ValueError(f"Provider metadata differs in {archive.name}")
                found = True
    if not found:
        raise ValueError(f"Missing provider metadata in {archive.name}")
    return {"name": archive.name, "sha256": digest.hexdigest()}


def qualification_report(inventory, *, schema_checked, repository_root=REPOSITORY_ROOT, resolver_dir=None):
    """Collect the checked source routes and declarations without running a provider."""
    descriptors = {}
    for provider, package in (("codex", "codex-app-server"), ("claude", "claude-cli")):
        path = Path("packages") / package / "resolvers" / package / "assets" / "agents-provider.json"
        contents = (repository_root / path).read_bytes()
        descriptor = json.loads(contents)
        if (
            not isinstance(descriptor, dict)
            or descriptor.get("id") != provider
            or type(descriptor.get("v")) is not int
            or descriptor["v"] != 1
        ):
            raise ValueError(f"Unexpected resolver identity or protocol in {path}")
        declaration = {"path": path.as_posix(), "sha256": hashlib.sha256(contents).hexdigest()}
        for field in ("capabilities", "inspect", "requires", "fork_recovery_requires", "reasoning_efforts"):
            if field not in descriptor and field in ("fork_recovery_requires", "reasoning_efforts"):
                continue
            values = descriptor.get(field, [])
            if (
                not isinstance(values, list)
                or any(not isinstance(value, str) or not value.strip() for value in values)
                or len(values) != len(set(values))
            ):
                raise ValueError(f"Invalid {field} declaration in {path}")
            declaration[field] = values if field == "reasoning_efforts" else sorted(values)
        for field in ("default_effort", "read_only_tools"):
            if field in descriptor:
                value = descriptor[field]
                if not isinstance(value, str):
                    raise ValueError(f"Invalid {field} declaration in {path}")
                declaration[field] = value
        if resolver_dir is not None:
            declaration["archive"] = check_packaged_descriptor(resolver_dir, package, contents)
        descriptors[provider] = declaration

    rows = inventory["protocol"] + inventory["workflows"]
    checks = workflow_checks(inventory, repository_root)
    related_protocol = {row["id"]: [] for row in inventory["workflows"]}
    for row in inventory["protocol"]:
        related_protocol[row["review_workflow"]].append(row["id"])
    counts = {}
    for surface in ("protocol", "desktop", "cli"):
        counts[surface] = dict(Counter(row["status"] for row in rows if row["surface"] == surface))
    return {
        "v": 1,
        "reference": inventory["reference"],
        "schema_checked": schema_checked,
        "schema_sha256": {name: pin["sha256"] for name, pin in inventory["schema"].items()},
        "declared_providers": descriptors,
        "source_status_counts": counts,
        "native_evidence_counts": dict(Counter(row["native_evidence"] for row in rows)),
        "protocol": inventory["protocol"],
        "workflows": [
            {
                **row,
                "native_check": checks[row["id"].partition(":")[2]],
                "related_protocol": related_protocol[row["id"]],
            }
            for row in inventory["workflows"]
        ],
    }


def main():
    """Check local evidence and optionally compare an explicit generated schema pin."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema-dir", type=Path)
    parser.add_argument("--codex-version")
    parser.add_argument("--report-json", action="store_true", help="Write the checked source inventory as JSON")
    parser.add_argument(
        "--resolver-dir", type=Path, help="Compare both packaged provider descriptors with source for --report-json"
    )
    arguments = parser.parse_args()
    if arguments.resolver_dir is not None and not arguments.report_json:
        parser.error("--resolver-dir requires --report-json")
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
    if arguments.report_json:
        try:
            report = qualification_report(
                inventory, schema_checked=arguments.schema_dir is not None, resolver_dir=arguments.resolver_dir
            )
        except (OSError, ValueError, tarfile.TarError, EOFError) as error:
            print(f"Cannot build parity report: {error}", file=sys.stderr)
            return 1
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print("Inventory references passed; native UI parity remains unqualified.")
    if not arguments.schema_dir:
        print("Schema drift check not requested; provide an explicit schema directory and version.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
