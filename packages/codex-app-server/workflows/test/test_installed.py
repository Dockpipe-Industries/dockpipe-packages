"""Consume an installed resolver over JSONL without Agents or DorkPipe."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[2]
CLI = os.environ.get("DOCKPIPE_BIN")


class InstalledConsumerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not CLI or not Path(CLI).is_absolute() or not os.access(CLI, os.X_OK):
            raise RuntimeError("DOCKPIPE_BIN must identify an executable by absolute path")

    def cli(self, *arguments, workspace=True):
        command = [CLI, *arguments]
        if workspace:
            command.extend(["--workdir", str(self.workspace)])
        return subprocess.check_output(
            command,
            cwd=self.workspace,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=45,
        ).strip()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state = root / "provider-state"
        self.store = root / "global" / "packages"
        self.store.mkdir(parents=True)
        inherited = ("SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "TMPDIR", "GOCACHE")
        self.environment = {key: os.environ[key] for key in inherited if key in os.environ}
        self.environment.update(
            HOME=str(root / "home"),
            USERPROFILE=str(root / "home"),
            LOCALAPPDATA=str(root / "local"),
            APPDATA=str(root / "roaming"),
            XDG_STATE_HOME=str(root / "state"),
            XDG_CACHE_HOME=str(root / "cache"),
            DOCKPIPE_PACKAGES_ROOT=str(self.store),
            DOCKPIPE_GLOBAL_ROOT=str(root / "global"),
            DOCKPIPE_WORKDIR=str(self.workspace),
            GOENV="off",
            GOWORK="off",
            GOTOOLCHAIN="local",
            GOPROXY="off",
            GONOPROXY="none",
            CGO_ENABLED="0",
        )
        self.assertIsNone(self.discover())
        self.compile_resolver()
        adapter = self.discover()
        self.assertIsNotNone(adapter)

        # Only expose the offline App Server fixture and the pinned Go toolchain.
        tools = root / "tools"
        tools.mkdir()
        go = Path(os.environ["GO_BIN"]).resolve(strict=True)
        fixture = tools / ("codex.exe" if os.name == "nt" else "codex")
        self.environment["PATH"] = os.pathsep.join((str(tools), str(go.parent)))
        subprocess.run(
            [go, "test", "-mod=readonly", "-buildvcs=false", "-c", "-o", fixture, "./cmd/agents-codex"],
            cwd=adapter.parent,
            env=self.environment,
            check=True,
            timeout=150,
        )
        self.assertTrue(os.access(fixture, os.X_OK))

    def compile_resolver(self):
        self.cli("package", "compile", "resolvers", "--from", str(PACKAGE), "--force")

    def discover(self):
        catalog = json.loads(self.cli("catalog", "list", "--format", "json"))
        resolvers = catalog.get("resolver_details") or []
        self.assertNotIn("dockpipe.agents", {item["name"] for item in resolvers})
        providers = [item["name"] for item in resolvers if item.get("capability") == "agents.chat"]
        if not providers:
            self.assertNotIn("codex-app-server", {item["name"] for item in resolvers})
            return None
        self.assertEqual(providers, ["codex-app-server"])
        assets = Path(self.cli("scope", "resolver", providers[0], "assets-dir")).resolve()
        self.assertTrue(assets.is_relative_to(self.workspace.parent))
        manifest = json.loads((assets / "agents-provider.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["v"], manifest["id"]), (1, "codex"))
        self.assertEqual(manifest["command"], ["python3", "adapter.py"])
        return assets / manifest["command"][1]

    def turn(self, prompt, *, thread=None, reasoning="low", read_only=True, respond=None):
        adapter = self.discover()
        if adapter is None:
            raise LookupError("Codex resolver is unavailable")
        start = {
            "v": 1,
            "op": "start",
            "prompt": prompt,
            "state_dir": str(self.state),
            "read_only": read_only,
            "reasoning": reasoning,
        }
        if thread:
            start["thread"] = thread

        with subprocess.Popen(
            [sys.executable, "-IB", adapter],
            cwd=self.workspace,
            env=self.environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        ) as process:
            watchdog = threading.Timer(150, process.kill)
            watchdog.start()
            events = []
            try:
                print(json.dumps(start), file=process.stdin, flush=True)
                # Closing stdin before done requests cancellation.
                for line in process.stdout:
                    event = json.loads(line)
                    events.append(event)
                    self.assertLessEqual(len(events), 10)
                    control = respond(event) if respond else None
                    if control:
                        print(json.dumps(control), file=process.stdin, flush=True)
                self.assertEqual(process.wait(), 0, events)
            finally:
                watchdog.cancel()
                if process.poll() is None:
                    process.kill()
        return events

    def state_snapshot(self):
        return {
            path.relative_to(self.state): hashlib.sha256(path.read_bytes()).digest()
            for path in self.state.rglob("*")
            if path.is_file()
        }

    def test_installed_module_uses_only_bundled_source_and_standard_library(self):
        assets = self.discover().parent
        go = Path(os.environ["GO_BIN"]).resolve(strict=True)

        def inspect(*arguments):
            return subprocess.check_output(
                [go, *arguments], cwd=assets, env=self.environment,
                stdin=subprocess.DEVNULL, text=True, timeout=45,
            )

        module = json.loads(inspect("mod", "edit", "-json"))
        self.assertEqual(module["Module"]["Path"], "dockpipe.packages/codex-app-server")
        self.assertFalse(module.get("Require"))
        self.assertFalse(module.get("Replace"))
        self.assertFalse(module.get("Toolchain"))
        expected = {assets / name for name in ("appserversupervisor", "providersession", "cmd/agents-codex")}
        targets = (("linux", "amd64"), ("windows", "amd64"), ("darwin", "amd64"), ("darwin", "arm64"))
        for system, machine in targets:
            with self.subTest(system=system, machine=machine):
                with patch.dict(self.environment, GOOS=system, GOARCH=machine):
                    paths = inspect(
                        "list", "-mod=readonly", "-buildvcs=false", "-deps",
                        "-f", "{{if not .Standard}}{{.Dir}}{{end}}",
                        "./cmd/agents-codex",
                    )
                self.assertEqual({Path(line).resolve(strict=True) for line in paths.splitlines() if line}, expected)

    @staticmethod
    def steer_on_delta(event):
        if event["type"] == "delta":
            return {"op": "steer", "text": "Please inspect the interface."}

    def test_missing_tools_leave_the_saved_thread_resumable(self):
        initial = self.turn("stream and steer", respond=self.steer_on_delta)
        self.assertEqual(initial[-1]["status"], "success", initial)
        thread = initial[0]["thread"]
        saved = self.state_snapshot()
        self.assertTrue(saved)

        empty = self.workspace.parent / "empty"
        empty.mkdir()
        go = Path(os.environ["GO_BIN"]).resolve(strict=True)
        if os.name == "nt":
            # Windows build agents may not have permission to create symlinks.
            go_only = go.parent
            self.assertFalse((go_only / "codex.exe").exists())
            self.assertFalse((go_only / "node_modules").exists())
        else:
            go_only = self.workspace.parent / "go-only"
            go_only.mkdir()
            (go_only / "go").symlink_to(go)

        for directory, diagnostic in (
            (empty, "Check the local Go toolchain and cache"),
            (go_only, "The Codex CLI was not found on PATH"),
        ):
            with self.subTest(directory=directory.name), patch.dict(self.environment, PATH=str(directory)):
                failed = self.turn("resume with no deltas", thread=thread)
                self.assertEqual([event["type"] for event in failed], ["done"])
                self.assertEqual(failed[0]["status"], "failure")
                self.assertIn(diagnostic, failed[0]["text"])
                self.assertEqual(self.state_snapshot(), saved)

        resumed = self.turn("resume with no deltas", thread=thread)
        self.assertEqual(resumed[0]["thread"], thread)
        self.assertEqual(resumed[-1]["status"], "success", resumed)

    def test_steering_and_exact_resume_after_reinstall(self):
        first = self.turn("stream and steer", respond=self.steer_on_delta)
        self.assertEqual(
            [event["type"] for event in first],
            ["thread", "tool", "tool", "delta", "usage", "done"],
            first,
        )
        thread = first[0]["thread"]
        self.assertEqual(thread, "thread-fixture")
        self.assertEqual(first[3]["text"], "draft")
        self.assertEqual(first[4]["run_tokens"], 130)
        self.assertEqual(first[-1]["status"], "success")

        saved = self.state_snapshot()
        self.assertTrue(saved)
        archives = list((self.store / "resolvers").glob("*-codex-app-server-*.tar.gz"))
        self.assertEqual(len(archives), 1)
        archive = archives[0]
        digest = hashlib.sha256(archive.read_bytes()).digest()
        self.cli("package", "uninstall", "--path", str(archive), workspace=False)
        self.assertFalse(archive.exists())
        with self.assertRaisesRegex(LookupError, "Codex resolver is unavailable"):
            self.turn("do not dispatch", thread=thread)
        self.assertEqual(self.state_snapshot(), saved)
        self.compile_resolver()
        self.assertEqual(hashlib.sha256(archive.read_bytes()).digest(), digest)
        self.assertEqual(self.state_snapshot(), saved)

        rejected = self.turn("resume with no deltas", thread=thread, reasoning="high")
        self.assertEqual([event["type"] for event in rejected], ["done"])
        self.assertEqual(rejected[0]["status"], "failure")
        self.assertIn("did not send this request", rejected[0]["text"])

        resumed = self.turn("resume with no deltas", thread=thread)
        self.assertEqual([event["type"] for event in resumed], ["thread", "delta", "usage", "done"])
        self.assertEqual(resumed[0]["thread"], thread)
        self.assertEqual(resumed[1]["text"], "final answer")
        self.assertEqual(resumed[2]["context_window"], 128000)
        self.assertNotIn("run_tokens", resumed[2])
        self.assertEqual(resumed[-1]["status"], "success")

        lost = self.turn("disconnect after ack", thread=thread)
        self.assertEqual([event["type"] for event in lost], ["thread", "done"])
        self.assertEqual(lost[-1]["status"], "unknown")

    def test_resume_after_account_or_thread_notice_never_redispatches(self):
        started = self.workspace.parent / "new-thread"
        resumed = self.workspace.parent / "resumed-turn"
        self.environment.update(
            AGENTS_CODEX_FIXTURE_IMAGE_THREAD_MARKER=str(started),
            AGENTS_CODEX_FIXTURE_RESUMED_TURN_START=str(resumed),
        )
        cases = (
            ("account update", "Codex sent an account notice."),
            ("login completed", "Codex sent an account notice."),
            ("login failed", "Codex sent an account notice."),
            ("thread closed", "Codex reported that this thread closed."),
            ("thread deleted", "Codex reported that this thread was deleted."),
            ("foreign thread deleted", "Codex disconnected before confirming the turn outcome."),
            ("malformed thread closed", "Codex disconnected before confirming the turn outcome."),
        )
        for prompt, diagnostic in cases:
            # The offline server uses a fixed thread ID. Each case needs its own idle claim.
            with self.subTest(prompt=prompt), patch.object(self, "state", self.state / prompt):
                initial = self.turn("stream and steer", respond=self.steer_on_delta)
                self.assertEqual(initial[-1]["status"], "success", initial)
                thread = initial[0]["thread"]
                self.assertTrue(started.is_file())
                started.unlink()
                self.assertFalse(resumed.exists())

                events = self.turn(prompt, thread=thread)
                self.assertEqual([event["type"] for event in events], ["thread", "done"], events)
                self.assertEqual(events[0]["thread"], thread)
                self.assertEqual(events[-1]["status"], "unknown")
                self.assertTrue(events[-1]["text"].startswith(diagnostic), events)
                self.assertTrue(resumed.is_file())
                resumed.unlink()
                self.assertFalse(started.exists())

                rejected = self.turn("resume with no deltas", thread=thread)
                self.assertEqual([event["type"] for event in rejected], ["done"], rejected)
                self.assertEqual(rejected[0]["status"], "failure")
                self.assertIn("did not send this request", rejected[0]["text"])
                self.assertFalse(started.exists())
                self.assertFalse(resumed.exists())
                for detail in ("private-", "enterprise_cbp_usage_based", "chatgpt"):
                    self.assertNotIn(detail, json.dumps(events + rejected))

    def test_unexpected_native_delegation_disconnects_without_import_or_resume(self):
        events = self.turn("native delegation")
        self.assertEqual([event["type"] for event in events], ["thread", "done"])
        self.assertEqual(events[-1]["status"], "unknown")
        self.assertIn("native subagent activity", events[-1]["text"])
        self.assertNotIn("private", json.dumps(events))

        resumed = self.workspace.parent / "resumed-turn"
        self.environment["AGENTS_CODEX_FIXTURE_RESUMED_TURN_START"] = str(resumed)
        rejected = self.turn("do not dispatch", thread=events[0]["thread"])
        self.assertEqual([event["type"] for event in rejected], ["done"])
        self.assertEqual(rejected[0]["status"], "failure")
        self.assertFalse(resumed.exists())

    def test_resume_rejects_changed_bindings_and_consumed_claim_without_dispatch(self):
        started = self.workspace.parent / "new-thread"
        resumed = self.workspace.parent / "resumed-turn"
        self.environment.update(
            AGENTS_CODEX_FIXTURE_IMAGE_THREAD_MARKER=str(started),
            AGENTS_CODEX_FIXTURE_RESUMED_TURN_START=str(resumed),
        )

        initial = self.turn("stream and steer", respond=self.steer_on_delta)
        self.assertEqual(initial[-1]["status"], "success", initial)
        thread = initial[0]["thread"]
        self.assertTrue(started.is_file())
        self.assertFalse(resumed.exists())
        started.unlink()

        def reject(target, *, read_only=True):
            events = self.turn("resume with no deltas", thread=target, read_only=read_only)
            self.assertEqual([event["type"] for event in events], ["done"], events)
            self.assertEqual(events[0]["status"], "failure")
            self.assertIn("did not send this request", events[0]["text"])
            self.assertFalse(started.exists())
            self.assertFalse(resumed.exists())

        reject("other-thread")
        reject(thread, read_only=False)
        other = self.workspace.parent / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other), patch.dict(self.environment, DOCKPIPE_WORKDIR=str(other)):
            reject(thread)

        for scenario in ("AGENTS_CODEX_FIXTURE_FAIL_RESUME", "AGENTS_CODEX_FIXTURE_ACTIVE_RESUME"):
            with self.subTest(scenario=scenario), patch.dict(self.environment, {scenario: "on"}):
                failed = self.turn("resume with no deltas", thread=thread)
                self.assertEqual([event["type"] for event in failed], ["done"], failed)
                self.assertEqual(failed[0]["status"], "failure")
                self.assertFalse(started.exists())
                self.assertFalse(resumed.exists())

        def compete_during_stream(event):
            if event["type"] == "delta":
                # The first consumer holds the claim until its turn completes.
                self.assertTrue(resumed.is_file())
                resumed.unlink()
                reject(thread)
                return self.steer_on_delta(event)

        owner = self.turn("stream and steer", thread=thread, respond=compete_during_stream)
        self.assertEqual(owner[0]["thread"], thread)
        self.assertEqual(owner[-1]["status"], "success", owner)
        self.assertFalse(resumed.exists())

        lost = self.turn("disconnect after ack", thread=thread)
        self.assertEqual([event["type"] for event in lost], ["thread", "done"])
        self.assertEqual(lost[0]["thread"], thread)
        self.assertEqual(lost[-1]["status"], "unknown")
        self.assertFalse(started.exists())
        self.assertTrue(resumed.is_file())
        resumed.unlink()
        reject(thread)
        reject(thread, read_only=False)

    def test_decline_latest_workspace_change(self):
        def decline(event):
            if event["type"] == "approval":
                self.assertEqual(event["approval_kind"], "workspace_change")
                self.assertIs(event["denial_ends_turn"], True)
                self.assertTrue(event["id"])
                self.assertTrue(event["text"].endswith("example.txt\n+latest\n"))
                self.assertNotIn("+intermediate", event["text"])
                return {"op": "decision", "id": event["id"], "allow": False}

        events = self.turn("revised patch", read_only=False, respond=decline)
        self.assertEqual(
            [event["type"] for event in events],
            ["thread", "tool", "tool", "approval", "decision_received", "done"],
            events,
        )
        self.assertEqual(events[3]["id"], events[4]["id"])
        self.assertEqual(events[-1]["status"], "failure")
        self.assertEqual(
            events[-1]["text"],
            "The requested approval was declined. Codex continuation could not be saved.",
        )
        self.assertNotIn("1710000000000", json.dumps(events))
        self.assertFalse((self.workspace / "example.txt").exists())

        # This denied turn did not establish an idle continuation. A consumer
        # retry must not start a replacement thread or submit a follow-up.
        started = self.workspace.parent / "new-thread"
        resumed = self.workspace.parent / "resumed-turn"
        self.environment.update(
            AGENTS_CODEX_FIXTURE_IMAGE_THREAD_MARKER=str(started),
            AGENTS_CODEX_FIXTURE_RESUMED_TURN_START=str(resumed),
        )
        rejected = self.turn("do not dispatch", thread=events[0]["thread"], read_only=False)
        self.assertEqual([event["type"] for event in rejected], ["done"], rejected)
        self.assertEqual(rejected[0]["status"], "failure")
        self.assertIn("did not send this request", rejected[0]["text"])
        self.assertFalse(started.exists())
        self.assertFalse(resumed.exists())

    def test_interrupt_after_fixture_decision(self):
        def interrupt(event):
            if event["type"] == "approval":
                return {"op": "decision", "id": event["id"], "allow": True}
            if event["type"] == "decision_received":
                return {"op": "cancel"}

        events = self.turn("request approval then interrupt", read_only=False, respond=interrupt)
        self.assertEqual(
            [event["type"] for event in events],
            ["thread", "tool", "approval", "decision_received", "done"],
            events,
        )
        self.assertEqual(events[-1]["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
