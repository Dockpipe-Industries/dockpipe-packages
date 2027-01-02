"""Strict release inputs, artifact receipts and source boundaries."""

import json
import re
from dataclasses import dataclass
from pathlib import Path


VERSION = r"(?:0|[1-9][0-9]{0,7})(?:\.(?:0|[1-9][0-9]{0,7})){2}"
NPM_NAME = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
NUGET_NAME = r"[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*"
SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
MAX_FILE = 16 * 1024 * 1024


@dataclass(frozen=True)
class Target:
    kind: str
    name: str
    source: Path
    files: tuple[str, ...]
    consumers: tuple[str, ...]
    scope: str = ""


@dataclass(frozen=True)
class Release:
    version: str
    targets: tuple[Target, ...]


@dataclass(frozen=True)
class Artifact:
    kind: str
    name: str
    destination: str
    filename: str
    bytes: int
    sha256: str
    installs: tuple[str, ...]
    private: bool


@dataclass(frozen=True)
class Report:
    version: str
    artifacts: list[Artifact]
    schema: int = 1
    mode: str = "dry-run"
    published: bool = False


def require(valid: bool, message: str) -> None:
    """Reject invalid input even when Python assertions are disabled."""
    if not valid:
        raise ValueError(message)


def unique_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON field")
    return result


def read_json(path: Path) -> dict:
    """Read bounded metadata without silently replacing duplicate fields."""
    require(path.is_file() and path.stat().st_size <= 256 * 1024, "missing or oversized JSON")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    require(isinstance(data, dict), "expected JSON object")

    return data


def source_path(root: Path, relative: str) -> Path:
    """Resolve a validated relative input without crossing filesystem links."""
    path = root

    for part in relative.split("/"):
        require(part not in {"", ".", ".."}, "invalid relative path")
        path = path / part
        require(not path.is_symlink(), "source links are forbidden")

    return path


def string_list(values: list, maximum: int) -> tuple[str, ...]:
    require(isinstance(values, list) and 1 <= len(values) <= maximum, "invalid list size")
    require(all(isinstance(value, str) for value in values), "expected a list of strings")
    require(len(set(values)) == len(values), "duplicate list item")
    return tuple(values)


def parse_target(root: Path, item: dict) -> Target:
    """Resolve only the files selected by the language-specific schema."""
    require(isinstance(item, dict), "expected target object")
    kind = item.get("kind")
    require(kind in ("nuget", "npm"), "unsupported target")
    fields = {"kind", "name", "source", "files"}
    if kind == "npm":
        fields.add("consumers")

    scope = ""
    if kind == "nuget" and "scope" in item:
        fields.add("scope")
        scope = item["scope"]
        require(isinstance(scope, str) and len(scope) <= 100 and re.fullmatch(NUGET_NAME, scope),
                "invalid assembly name")

    require(set(item) == fields, "unexpected or missing target fields")

    name = item["name"]
    pattern = NPM_NAME if kind == "npm" else NUGET_NAME
    require(isinstance(name, str) and len(name) <= 100 and re.fullmatch(pattern, name),
            "invalid package name")
    source = item["source"]
    require(isinstance(source, str) and re.fullmatch(rf"{SEGMENT}(/{SEGMENT})*", source),
            "invalid source directory")
    directory = source_path(root, source)
    files = string_list(item["files"], 128)
    if kind == "npm":
        consumers = string_list(item["consumers"], 3)
        require("npm" in consumers and set(consumers) <= {"npm", "yarn", "pnpm"},
                "npm is required and only npm, yarn and pnpm are supported")
        file_pattern = rf"dist/({SEGMENT}/)*{SEGMENT}\.(js|d\.ts)"
    else:
        consumers = ("dotnet",)
        file_pattern = rf"{SEGMENT}\.cs"

    for filename in files:
        require(re.fullmatch(file_pattern, filename), "invalid target file")
        path = source_path(directory, filename)
        require(path.is_file() and 0 < path.stat().st_size <= MAX_FILE,
                f"missing, empty or oversized file: {filename}")

    return Target(kind, name, directory, files, consumers, scope)


def read_release(root: Path, manifest: str) -> Release:
    """Validate the full release before starting any packaging tool."""
    require(re.fullmatch(rf"{SEGMENT}(/{SEGMENT})*", manifest), "invalid manifest path")
    data = read_json(source_path(root, manifest))
    require(set(data) == {"schema", "version", "targets"}, "unexpected or missing release fields")
    require(type(data["schema"]) is int and data["schema"] == 1, "unsupported release schema")
    version = data["version"]
    require(isinstance(version, str) and re.fullmatch(VERSION, version), "expected major.minor.patch")
    items = data["targets"]
    require(isinstance(items, list) and 1 <= len(items) <= 16, "expected one to sixteen targets")
    targets = tuple(parse_target(root, item) for item in items)
    identities = {(target.kind, target.name.lower()) for target in targets}
    require(len(identities) == len(targets), "duplicate release target")

    return Release(version, targets)
