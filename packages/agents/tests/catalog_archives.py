"""Check the compiled Agents catalog against its package-owned source trees."""

import hashlib
import json
from pathlib import Path
import tarfile


PACKAGES = Path(__file__).resolve().parents[2]
PAGE = PACKAGES / "agents/resolvers/dockpipe.agents"
SNAPSHOT = PAGE / "assets/ui/snapshot"
RUNTIME = ".dockpipe/runtime.effective.json"
HOST_TOOLS = {
    "resolvers/dockpipe.agents": ("python3",),
    "resolvers/claude-cli": ("claude", "python3"),
    "resolvers/codex-app-server": ("codex", "go", "python3"),
}


def catalog_sources(views):
    sources = {
        "resolvers/dockpipe.agents": PAGE,
        "resolvers/claude-cli": PACKAGES / "claude-cli/resolvers/claude-cli",
        "resolvers/codex-app-server": PACKAGES / "codex-app-server/resolvers/codex-app-server",
        "workflows/agents.snapshot": SNAPSHOT,
    }
    for name in views:
        sources[f"workflows/{name}"] = PACKAGES / "agents/workflows" / name
    return sources


def expected_files(root, source):
    names = {"package.yml"}
    if root.startswith("workflows/"):
        names.update({"config.yml", RUNTIME})
        names.add("assets/snapshot.sh" if source == SNAPSHOT else "launch.sh")
        return names

    names.add("profile")
    if source == PAGE:
        names.update({
            "assets/ui/surface.json",
            "assets/ui/snapshot/config.yml",
            "assets/ui/snapshot/package.yml",
            "assets/ui/snapshot/assets/snapshot.sh",
        })
        names.update(path.relative_to(source).as_posix() for path in source.glob("assets/*.py"))
    else:
        names.update({"assets/adapter.py", "assets/agents-provider.json"})
        if root == "resolvers/claude-cli":
            names.add("README.md")
        else:
            names.update({"assets/LICENSE", "assets/go.mod"})
            for directory in ("appserversupervisor", "providersession", "cmd/agents-codex"):
                for path in (source / "assets" / directory).glob("*.go"):
                    names.add(path.relative_to(source).as_posix())
    return names


def check_dependencies(root, source, compiled):
    """Compare dependency fields in the pinned compiler's normalized output."""
    expected = []
    tools = HOST_TOOLS.get(root)
    if tools:
        if source != PAGE:
            expected.append("capability: agents.chat")
            descriptor = json.loads((source / "assets/agents-provider.json").read_text(encoding="utf-8"))
            if sorted(descriptor["requires"]) != sorted(tools):
                raise ValueError(f"Provider descriptor differs from dependency contract for {root}")
        expected.extend(["dependencies:", "    host:"])
        for tool in tools:
            expected.extend([f"        - command: {tool}", f"          id: {tool}"])
    elif source != SNAPSHOT:
        expected.extend(["requires_resolvers:", "    - dockpipe.agents"])

    # Only the compiler's fixed block layout is accepted here. Descriptions
    # are free-form labels and do not select a host command.
    actual = []
    in_section = False
    for line in compiled:
        if not line.startswith(" "):
            key = line.partition(":")[0]
            in_section = key in {"dependencies", "capability"} or key.startswith("requires_")
        if in_section and not line.startswith("          description: "):
            actual.append(line)
    if actual != expected:
        raise ValueError(f"Unexpected dependency contract for {root}")


def check_manifest(root, source, text):
    # Dockpipe normalizes YAML and fills in catalog fields during compilation.
    family, name = root.split("/")
    original = (source / "package.yml").read_text(encoding="utf-8").splitlines()
    versions = [line for line in original if line.startswith("version: ")]
    if len(versions) != 1:
        raise ValueError(f"Missing or ambiguous source version for {root}")
    compiled = text.splitlines()
    identity = (
        "schema: 1",
        f"kind: {family[:-1]}",
        f"name: {name}",
        versions[0],
        "namespace: dockpipeproject",
        "license: Apache-2.0",
    )
    for field in identity:
        key = field.split(":", 1)[0] + ":"
        if field not in original or [line for line in compiled if line.startswith(key)] != [field]:
            raise ValueError(f"Unexpected {key} in {root}/package.yml")
    check_dependencies(root, source, compiled)


def check_archive(archive, sources):
    root = None
    seen = set()
    with tarfile.open(archive) as content:
        for member in content:
            if root is None:
                root = "/".join(member.name.split("/")[:2])
                if root not in sources:
                    raise ValueError(f"Unknown package root: {root}")
                source = sources[root]
                expected = {f"{root}/{name}" for name in expected_files(root, source)}
            if member.isdir():
                if not any(name.startswith(member.name + "/") for name in expected):
                    raise ValueError(f"Unexpected archive directory: {member.name}")
                continue
            if not member.isfile() or member.name in seen:
                raise ValueError(f"Non-regular or duplicate member: {member.name}")
            if member.name not in expected:
                raise ValueError(f"Unexpected archive member: {member.name}")
            seen.add(member.name)
            relative = member.name.removeprefix(root + "/")
            data = content.extractfile(member).read()
            if b"\0" in data:
                raise ValueError(f"Binary payload: {member.name}")
            text = data.decode("utf-8")
            if relative == "package.yml":
                check_manifest(root, source, text)
            elif relative == RUNTIME:
                runtime = json.loads(text)
                name = root.split("/")[1]
                if runtime["workflow_name"] != name or runtime["package_name"] != name:
                    raise ValueError(f"Unexpected runtime identity for {root}")
                if runtime["security"]["network"]["mode"] != "offline":
                    raise ValueError(f"Expected offline workflow: {root}")
            elif data != (source / relative).read_bytes():
                raise ValueError(f"Compiled file differs from source: {member.name}")
    if not root:
        raise ValueError("Empty package archive")
    if expected != seen:
        raise ValueError(f"Missing archive members: {sorted(expected - seen)}")
    return root, len(seen)


def check_store(store, views):
    sources = catalog_sources(views)
    report = {}
    for archive in sorted(store.rglob("*.tar.gz")):
        root, count = check_archive(archive, sources)
        if root in report:
            raise ValueError(f"Duplicate package: {root}")
        report[root] = {
            "files": count,
            "bytes": archive.stat().st_size,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        }
    if sources.keys() != report.keys():
        raise ValueError(f"Missing packages: {sorted(sources.keys() - report.keys())}")
    return report


def check_store_export(output, views, compiled):
    """Bind the local store index and checksum files to the reviewed archive bytes."""
    sources = catalog_sources(views)
    manifest = output / "packages-store-manifest.json"
    for path in output.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular store file: {path.name}")
    index = json.loads(manifest.read_text(encoding="utf-8"))
    packages = index["packages"]
    if index["schema"] != 1 or set(packages) != {"resolvers", "workflows"}:
        raise ValueError("Unexpected store manifest format")

    remaining = set(sources)
    expected_files = {manifest.name}
    for family, entries in packages.items():
        for entry in entries:
            name = entry["name"]
            root = f"{family}/{name}"
            if root not in remaining:
                raise ValueError(f"Duplicate or unexpected store entry: {root}")
            remaining.remove(root)
            source = (sources[root] / "package.yml").read_text(encoding="utf-8")
            version = entry["version"]
            if not isinstance(version, str) or f"version: {version}" not in source.splitlines():
                raise ValueError(f"Unexpected store version for {root}")
            filename = f"dockpipe-{family[:-1]}-{name}-{version}.tar.gz"
            if entry["tarball"] != filename:
                raise ValueError(f"Unexpected store filename for {root}")
            archive = output / filename
            checksum = output / (filename + ".sha256")
            expected_files.update((archive.name, checksum.name))
            record = compiled[root]
            if entry["size_bytes"] != record["bytes"] or archive.stat().st_size != record["bytes"]:
                raise ValueError(f"Store size differs for {root}")
            digest = record["sha256"]
            if entry["sha256"] != digest or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Store digest differs for {root}")
            if checksum.read_text(encoding="ascii").strip() != digest:
                raise ValueError(f"Store checksum differs for {root}")
            provider = family == "resolvers" and name != "dockpipe.agents"
            if entry.get("capability", "") != ("agents.chat" if provider else ""):
                raise ValueError(f"Unexpected provider capability for {root}")

    if remaining:
        raise ValueError(f"Missing store entries: {sorted(remaining)}")
    if {path.name for path in output.iterdir()} != expected_files:
        raise ValueError("Unexpected store output files")
