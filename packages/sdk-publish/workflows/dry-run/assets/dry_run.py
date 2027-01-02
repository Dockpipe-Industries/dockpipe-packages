"""Produce a complete set of verified local SDK candidates or no output."""

import argparse
import hashlib
import json
import signal
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from subprocess import TimeoutExpired

import npm
import nuget

from release import Artifact, Release, Report, read_release, require


def prepare(release: Release, output: Path) -> Report:
    """Move the completed artifact set into a fresh output directory on success."""
    require(not output.exists() and not output.is_symlink(), "output must be new")
    artifacts = []
    # Tool processes must not inherit package-manager settings from the source tree.
    with (
        tempfile.TemporaryDirectory() as temporary,
        tempfile.TemporaryDirectory(dir=output.parent) as staging,
    ):
        scratch = Path(temporary)
        bundle = Path(staging) / "bundle"
        bundle.mkdir()

        for index, target in enumerate(release.targets):
            work = scratch / str(index)
            work.mkdir()
            if target.kind == "nuget":
                archive = nuget.package(target, release.version, work, bundle)
                destination = "nuget.org"
                private = False
            elif target.kind == "npm":
                archive, private = npm.package(target, release.version, work, bundle)
                destination = "registry.npmjs.org"
            else:
                raise ValueError("unsupported target")

            artifacts.append(Artifact(
                kind=target.kind,
                name=target.name,
                destination=destination,
                filename=archive.name,
                bytes=archive.stat().st_size,
                sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                installs=target.consumers,
                private=private,
            ))

        report = Report(release.version, artifacts)
        receipt = json.dumps(asdict(report), indent=2) + "\n"
        (bundle / "report.json").write_text(receipt, encoding="utf-8")
        bundle.rename(output)

        return report


def terminate(signum: int, frame) -> None:
    """Unwind active subprocess and scratch contexts on workflow cancellation."""
    raise SystemExit(128 + signum)


def main() -> None:
    """Use explicit local paths. No registry, credential or delivery options exist."""
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    try:
        release = read_release(args.root.resolve(strict=True), args.manifest)
        prepare(release, args.output.absolute())
    except (ValueError, OSError, TimeoutExpired) as error:
        sys.exit(f"SDK dry run failed: {error}")

    print(f"SDK dry run completed: {args.output / 'report.json'}")


if __name__ == "__main__":
    main()
