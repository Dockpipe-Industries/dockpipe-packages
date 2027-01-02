"""Package an explicit ESM distribution and verify offline consumer installs."""

import io
import json
import re
import shutil
import tarfile
from pathlib import Path
from typing import TypedDict

from local_tools import run
from release import NPM_NAME, VERSION, Target, read_json, require, source_path


class OptionalPackageFields(TypedDict, total=False):
    """Source fields retained when declared by the producer."""

    private: bool
    types: str
    engines: dict[str, str]
    dependencies: dict[str, str]


class PackageManifest(OptionalPackageFields):
    """Selected ESM archive contents, without lifecycle hooks."""

    name: str
    version: str
    type: str
    exports: dict[str, str]
    files: list[str]


class PnpmSettings(TypedDict):
    """Pin the consumer's transitive packages to local archives."""

    overrides: dict[str, str]


class ManagerSettings(TypedDict, total=False):
    """Optional Yarn resolutions or pnpm settings for the selected client."""

    resolutions: dict[str, str]
    pnpm: PnpmSettings


class ConsumerManifest(ManagerSettings):
    """Required fields for an isolated, non-publishable consumer."""

    private: bool
    dependencies: dict[str, str]


def exact_dependencies(values: dict) -> None:
    """Reject URLs, mutable ranges, local paths and remote dependency protocols."""
    require(isinstance(values, dict) and len(values) <= 32, "invalid npm dependencies")

    for name, version in values.items():
        require(re.fullmatch(NPM_NAME, name) and len(name) <= 100, "invalid npm dependency name")
        require(isinstance(version, str) and re.fullmatch(VERSION, version),
                "npm dependencies require exact stable versions")


def metadata(target: Target, version: str) -> PackageManifest:
    """Accept an explicit ESM entry and optional types, keeping private packages private."""
    data = read_json(source_path(target.source, "package.json"))
    require(data.get("name") == target.name and data.get("version") == version,
            "npm identity or version mismatch")
    require(data.get("type") == "module", "expected an ESM package")
    require(type(data.get("private", False)) is bool, "invalid private flag")
    require(not any(key in data for key in ("publishConfig", "workspaces", "peerDependencies",
                                             "optionalDependencies", "bundledDependencies",
                                             "bundleDependencies")),
            "unsupported npm delivery or dependency configuration")
    require("imports" not in data, "package-local npm imports are unsupported")
    exports = data.get("exports")
    require(isinstance(exports, dict) and set(exports) in ({"import"}, {"import", "types"}),
            "expected import and optional types exports")

    for key, filename in exports.items():
        suffix = ".js" if key == "import" else ".d.ts"
        require(isinstance(filename, str) and filename.startswith("./") and filename.endswith(suffix)
                and filename[2:] in target.files, "npm export missing from selected files")

    exact_dependencies(data.get("dependencies", {}))
    require(target.name not in data.get("dependencies", {}), "self-dependency is forbidden")
    result: PackageManifest = {
        "name": target.name,
        "version": version,
        "type": "module",
        "exports": exports,
        "files": list(target.files),
    }
    if "private" in data:
        result["private"] = data["private"]

    if "types" in data:
        require("types" in exports and data["types"] == exports["types"],
                "npm types must match the declaration export")
        result["types"] = data["types"]

    if "engines" in data:
        engines = data["engines"]
        require(isinstance(engines, dict) and all(isinstance(value, str) for value in engines.values()),
                "invalid npm engines")
        result["engines"] = engines

    if "dependencies" in data:
        result["dependencies"] = data["dependencies"]

    return result


def pack(directory: Path, source: Path) -> Path:
    """Create a single local archive without invoking package hooks."""
    directory.mkdir()
    run(directory, "npm", "pack", "--silent", str(source))
    archives = list(directory.glob("*.tgz"))
    require(len(archives) == 1, "expected one npm archive")

    return archives[0]


def verify_archive(archive: Path, stage: Path, files: tuple[str, ...]) -> None:
    """Compare the exact package payload with the staged allowlist."""
    expected = {f"package/{name}" for name in ("package.json", *files)}

    with tarfile.open(archive, "r:gz") as package_file:
        for member in package_file:
            require(member.isfile() and member.name in expected, "unexpected npm package member")
            expected.remove(member.name)
            source = stage / member.name.removeprefix("package/")
            require(package_file.extractfile(member).read() == source.read_bytes(),
                    "npm pack changed a staged file")

    require(not expected, "npm archive omitted files")


def local_dependencies(target: Target, dependencies: dict, work: Path) -> dict[str, Path]:
    """Prepare exact, already installed direct dependencies for the offline consumer."""
    archives = {}

    for index, (name, version) in enumerate(dependencies.items()):
        source = source_path(target.source, f"node_modules/{name}")
        data = read_json(source_path(source, "package.json"))
        require(data.get("name") == name and data.get("version") == version,
                "installed npm dependency mismatch")
        require(not data.get("dependencies") and not data.get("peerDependencies"),
                "transitive npm dependencies unsupported")
        exact_dependencies(data.get("optionalDependencies", {}))
        archives[name] = pack(work / f"dependency-{index}", source)

    return archives


def yarn_dependency(archive: Path) -> Path:
    """Yarn Classic resolves omitted optional packages before it checks --ignore-optional.

    Remove those edges from a disposable copy of the dependency manifest only.
    The SDK and its original dependency archives are never changed.
    """
    destination = archive.with_name("yarn-" + archive.name)

    with tarfile.open(archive, "r:gz") as source, tarfile.open(destination, "w:gz") as output:
        for member in source:
            require(member.isfile(), "expected a regular npm dependency file")
            content = source.extractfile(member)
            if member.name == "package/package.json":
                require(member.size <= 256 * 1024, "oversized dependency metadata")
                data = json.load(content)
                data.pop("optionalDependencies", None)
                encoded = json.dumps(data).encode("utf-8")
                member.size = len(encoded)
                content = io.BytesIO(encoded)

            output.addfile(member, content)

    return destination


def install(manager: str,
    target: Target,
    archive: Path,
    archives: dict[str, Path],
    work: Path,
) -> None:
    """Install the candidate and verify the entry files without running SDK code."""
    consumer = work / manager
    consumer.mkdir()
    dependencies = {}

    for name, path in archives.items():
        if manager == "yarn":
            path = yarn_dependency(path)

        dependencies[name] = f"file:../{path.relative_to(work)}"

    packages = {target.name: f"file:../{archive.relative_to(work)}", **dependencies}
    settings: ConsumerManifest = {"private": True, "dependencies": packages}
    if manager == "yarn":
        settings["resolutions"] = dependencies
        flags = ["--non-interactive", "--no-lockfile", "--ignore-optional"]
    elif manager == "pnpm":
        settings["pnpm"] = {"overrides": dependencies}
        flags = ["--no-optional", "--store-dir", str(work / "pnpm-store")]
    else:
        flags = ["--no-audit", "--no-fund", "--no-package-lock", "--omit=optional"]

    (consumer / "package.json").write_text(json.dumps(settings), encoding="utf-8")
    run(consumer, manager, "install", *flags)

    installed = consumer / "node_modules" / target.name

    for filename in ("package.json", *target.files):
        require((installed / filename).read_bytes() == (work / "stage" / filename).read_bytes(),
                f"{manager} consumer received different bytes")


def package(target: Target, version: str, work: Path, output: Path) -> tuple[Path, bool]:
    """Package only selected files. Dependency archives stay in scratch storage."""
    data = metadata(target, version)
    stage = work / "stage"
    stage.mkdir()
    (stage / "package.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    for filename in target.files:
        destination = stage / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target.source / filename, destination)

    archive = pack(work / "candidate", stage)
    verify_archive(archive, stage, target.files)
    dependencies = local_dependencies(target, data.get("dependencies", {}), work)

    for manager in target.consumers:
        install(manager, target, archive, dependencies, work)

    require(not (output / archive.name).exists(), "npm archive filename collision")

    return shutil.copyfile(archive, output / archive.name), data.get("private", False)
