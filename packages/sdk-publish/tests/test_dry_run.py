"""Release contract, local-only command boundary and complete installation checks."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[1]
ASSETS = PACKAGE / "workflows" / "dry-run" / "assets"
sys.path.insert(0, str(ASSETS))

import dry_run
import local_tools
import npm
import release


class DryRunTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.output = self.root / "result"
        self.javascript = self.root / "client"
        (self.javascript / "dist").mkdir(parents=True)
        (self.javascript / "dist/index.js").write_text("export const answer = 42;\n")
        (self.javascript / "dist/index.d.ts").write_text("export declare const answer: number;\n")
        (self.javascript / "dist/extra.js").write_text("throw new Error('unselected');\n")
        self.metadata = {
            "name": "@fixture/arithmetic",
            "version": "1.2.3",
            "private": True,
            "type": "module",
            "exports": {"types": "./dist/index.d.ts", "import": "./dist/index.js"},
            "scripts": {"prepack": "exit 7", "install": "exit 8"},
        }
        self.write_metadata()
        self.target = {
            "kind": "npm",
            "name": self.metadata["name"],
            "source": "client",
            "files": ["dist/index.js", "dist/index.d.ts"],
            "consumers": ["npm"],
        }
        self.manifest = {"schema": 1, "version": "1.2.3", "targets": [self.target]}

    def write_metadata(self):
        (self.javascript / "package.json").write_text(json.dumps(self.metadata))

    def load(self):
        (self.root / "sdk-release.json").write_text(json.dumps(self.manifest))
        return release.read_release(self.root, "sdk-release.json")

    def test_rejects_unknown_settings_and_targets(self):
        for key in ("publish", "registry", "token", "command", "dryRun"):
            with self.subTest(key=key):
                self.manifest[key] = True
                with self.assertRaises(ValueError):
                    self.load()
                del self.manifest[key]
                self.target[key] = True
                with self.assertRaises(ValueError):
                    self.load()
                del self.target[key]
        self.manifest["targets"].append(self.target)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.load()
        self.target["kind"] = "future"
        with self.assertRaisesRegex(ValueError, "unsupported target"):
            self.load()

    def test_example_and_schema_agree(self):
        schema = release.read_json(PACKAGE / "schemas/sdk-release-v1.schema.json")
        example = release.read_json(PACKAGE / "examples/testpipe.json")
        self.assertEqual(set(schema["required"]), set(example))
        self.assertEqual(schema["properties"]["schema"]["const"], example["schema"])
        self.assertRegex(example["version"], schema["properties"]["version"]["pattern"])
        rules = schema["properties"]["targets"]["items"]
        for target in example["targets"]:
            directory = self.root / target["source"]
            directory.mkdir(parents=True)
            language = rules["then"] if target["kind"] == "nuget" else rules["else"]
            properties = language["properties"]
            self.assertRegex(target["name"], properties["name"]["pattern"])
            for filename in target["files"]:
                self.assertRegex(filename, properties["files"]["items"]["pattern"])
                path = directory / filename
                path.parent.mkdir(exist_ok=True)
                path.write_text("fixture")
        self.manifest = example
        targets = self.load().targets
        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0].name, "DockPipe.TestPipe")
        self.assertEqual(targets[0].scope, "TestPipe")

    def test_rejects_malformed_release(self):
        for field, value in (("schema", True), ("schema", 2), ("version", "01.2.3"),
                             ("version", "latest"), ("targets", [])):
            with self.subTest(field=field, value=value):
                original = self.manifest[field]
                self.manifest[field] = value
                with self.assertRaises(ValueError):
                    self.load()
                self.manifest[field] = original
        # Raw input exercises duplicate JSON keys, which a dict cannot represent.
        (self.root / "bad.json").write_text('{"schema":1,"schema":2}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            release.read_release(self.root, "bad.json")

    def test_rejects_unsafe_package_inputs(self):
        for field, value in (("name", "--publish"), ("source", "../outside"),
                             ("files", ["dist/../package.json"]), ("files", [".npmrc"]),
                             ("consumers", ["npm", "publish"]), ("consumers", ["yarn"])):
            with self.subTest(field=field):
                original = self.target[field]
                self.target[field] = value
                with self.assertRaises(ValueError):
                    self.load()
                self.target[field] = original
        (self.javascript / "dist/link.js").symlink_to("index.js")
        self.target["files"].append("dist/link.js")
        with self.assertRaisesRegex(ValueError, "links"):
            self.load()

    def test_rejects_publish_configuration_and_mutable_dependencies(self):
        target = self.load().targets[0]
        for field, value in (("publishConfig", {}), ("dependencies", {"example": "latest"}),
                             ("version", "1.2.4"), ("exports", {"import": "./dist/extra.js"})):
            with self.subTest(field=field):
                data = {**self.metadata, field: value}
                (self.javascript / "package.json").write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    npm.metadata(target, "1.2.3")

    def test_keeps_only_matching_declaration_paths(self):
        target = self.load().targets[0]
        self.metadata["types"] = "./dist/index.d.ts"
        self.write_metadata()
        self.assertEqual(npm.metadata(target, "1.2.3")["types"], self.metadata["types"])
        self.metadata["types"] = "./missing.d.ts"
        self.write_metadata()
        with self.assertRaisesRegex(ValueError, "types"):
            npm.metadata(target, "1.2.3")

    def test_rejects_package_local_import_mappings(self):
        self.metadata["imports"] = {"#answer": "./dist/index.js"}
        self.write_metadata()
        with self.assertRaisesRegex(ValueError, "imports"):
            npm.metadata(self.load().targets[0], "1.2.3")

    def test_cli_rejects_delivery_switch(self):
        self.load()
        invocation = [
            sys.executable, "-E", "-s", "-B", str(ASSETS / "dry_run.py"),
            "--root", str(self.root), "--manifest", "sdk-release.json",
            "--output", str(self.output), "--publish",
        ]
        result = subprocess.run(invocation, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.output.exists())

    def test_process_boundary(self):
        with patch.dict(os.environ, {"NPM_TOKEN": "fixture", "NODE_OPTIONS": "fixture"}):
            env = local_tools.environment(self.root)
        self.assertNotIn("NPM_TOKEN", env)
        self.assertNotIn("NODE_OPTIONS", env)
        self.assertEqual(env["COREPACK_ENABLE_NETWORK"], "0")
        self.assertEqual(env["NPM_CONFIG_OFFLINE"], "true")
        with patch.object(local_tools.subprocess, "Popen") as popen:
            for tool in ("npm", "yarn", "pnpm", "dotnet", "git", "gh"):
                for action in ("publish", "push", "nuget", "tag", "release"):
                    with self.assertRaises(ValueError):
                        local_tools.run(self.root, tool, action)
            popen.assert_not_called()
            popen.return_value.__enter__.return_value.wait.return_value = 0
            for manager in ("npm", "pnpm", "yarn"):
                local_tools.run(self.javascript, manager, "install")
                self.assertEqual(popen.call_args.args[0],
                                 [manager, "install", "--offline", "--ignore-scripts"])

    def test_failure_preserves_existing_output(self):
        self.output.mkdir()
        (self.output / "existing").write_text("keep")
        with self.assertRaisesRegex(ValueError, "must be new"):
            dry_run.prepare(self.load(), self.output)
        self.assertEqual((self.output / "existing").read_text(), "keep")

    def test_install_failure_exposes_no_candidates(self):
        with patch.object(npm, "install", side_effect=ValueError("install failed")):
            with self.assertRaisesRegex(ValueError, "install failed"):
                dry_run.prepare(self.load(), self.output)
        self.assertFalse(self.output.exists())

    def test_offline_consumer_installs(self):
        library = self.root / "library"
        library.mkdir()
        (library / "Arithmetic.cs").write_text("public class Arithmetic {}\n")
        (library / "ignored.csproj").write_text("An upstream project must never be opened.")
        self.manifest["targets"].append({
            "kind": "nuget",
            "name": "Fixture.Arithmetic",
            "scope": "Arithmetic",
            "source": "library",
            "files": ["Arithmetic.cs"],
        })
        dependency = self.javascript / "node_modules" / "direct"
        dependency.mkdir(parents=True)
        dependency_metadata = {
            "name": "direct",
            "version": "2.0.0",
            "optionalDependencies": {"unavailable-platform": "2.0.0"},
            "scripts": {"prepare": "exit 9", "install": "exit 10"},
        }
        (dependency / "package.json").write_text(json.dumps(dependency_metadata))
        self.metadata["dependencies"] = {"direct": "2.0.0"}
        self.write_metadata()
        managers = os.environ.get("SDK_TEST_NPM_CLIENTS", "npm").split(",")
        self.target["consumers"] = managers
        dry_run.prepare(self.load(), self.output)
        receipt = release.read_json(self.output / "report.json")
        self.assertEqual(receipt["mode"], "dry-run")
        self.assertFalse(receipt["published"])
        self.assertEqual(receipt["version"], "1.2.3")
        client, library = receipt["artifacts"]
        self.assertEqual(client["destination"], "registry.npmjs.org")
        self.assertEqual(client["installs"], managers)
        self.assertTrue(client["private"])
        self.assertEqual(library["destination"], "nuget.org")
        self.assertEqual(library["installs"], ["dotnet"])
        for artifact in receipt["artifacts"]:
            contents = (self.output / artifact["filename"]).read_bytes()
            self.assertEqual(len(contents), artifact["bytes"])
            self.assertEqual(hashlib.sha256(contents).hexdigest(), artifact["sha256"])
        with tarfile.open(self.output / client["filename"]) as archive:
            self.assertEqual(set(archive.getnames()), {
                "package/package.json", "package/dist/index.js", "package/dist/index.d.ts",
            })
            data = json.load(archive.extractfile("package/package.json"))
            self.assertTrue(data["private"])
            self.assertNotIn("scripts", data)
            self.assertEqual(data["dependencies"], self.metadata["dependencies"])
        self.assertEqual(release.read_json(dependency / "package.json"), dependency_metadata)
