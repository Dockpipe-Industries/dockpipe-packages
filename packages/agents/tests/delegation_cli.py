#!/usr/bin/env python3
"""Offline CLI peers for the installed two-provider delegation test."""

import json
import os
from pathlib import Path
import sys
import time
import uuid


def emit(**record):
    print(json.dumps(record), flush=True)


def reply(provider, thread, resumed, prompt, **settings):
    directory = Path(os.environ["DELEGATION_FIXTURE"])
    request = {
        "provider": provider, "thread": thread, "resumed": resumed,
        "prompt": prompt, **settings,
    }
    name = uuid.uuid4().hex
    temporary = directory / (name + ".tmp")
    temporary.write_text(json.dumps(request), encoding="utf-8")
    temporary.rename(directory / (name + ".json"))

    if os.environ.get("DELEGATION_REPLY_FILE"):
        response = Path(os.environ["DELEGATION_REPLY_FILE"]).read_text(encoding="utf-8")
        return {"text": response, "failed": False}

    if os.environ.get("FIXTURE_CLASSIFICATION") == "1":
        phase = "priority" if resumed else "classification"
        return {
            "text": "high" if resumed else "build",
            "failed": False,
            "disconnect": (directory / f"disconnect-{phase}").exists(),
        }

    # The harness releases the workers only after both have sent their requests.
    response = directory / (name + ".reply")
    deadline = time.monotonic() + 45

    while not response.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("No fixture response")

        time.sleep(0.01)

    return json.loads(response.read_text(encoding="utf-8"))


def claude(arguments):
    if arguments == ["--version"]:
        print(os.environ.get("DELEGATION_CLAUDE_VERSION", "2.1.99") + " (Claude Code)")
        return

    if arguments == ["--help"]:
        print("--print --input-format --output-format --include-partial-messages --verbose")
        print("--resume --model --permission-mode --tools --safe-mode --strict-mcp-config --disallowedTools")
        print("--effort <level> Effort (low, medium, high)")
        return

    if arguments == ["auth", "status"]:
        # Only the disposable copy in this case's private fixture directory moves.
        disposable = Path(__file__)
        if disposable.name == "claude-once" and disposable.parent == Path(os.environ["DELEGATION_FIXTURE"]):
            disposable.rename(disposable.with_suffix(".paused"))

        emit(loggedIn=os.environ.get("DELEGATION_CLAUDE_SIGNED_OUT") != "1")
        return

    resumed = "--resume" in arguments
    thread = arguments[arguments.index("--resume") + 1] if resumed else str(uuid.uuid4())
    emit(type="system", subtype="init", session_id=thread)
    response = reply("claude", thread, resumed, sys.stdin.read(), arguments=arguments)
    if response.get("failed_write") or response.get("pending_write") or response.get("overlapping_writes"):
        request = {
            "type": "tool_use",
            "id": "write-1",
            "name": "Write",
            "input": {"file_path": "fixture-private.txt", "content": "fixture-private-content"},
        }
        emit(type="assistant", session_id=thread, message={"content": [request]})

    if response.get("overlapping_writes"):
        second = dict(request, id="write-2")
        emit(type="assistant", session_id=thread, message={"content": [second]})
        # The second call completed twice on the wire. The first never returned.
        completed = {
            "type": "tool_result",
            "tool_use_id": "write-2",
            "is_error": False,
            "content": "fixture-private-result",
        }

        for _ in range(2):
            emit(type="user", session_id=thread, message={"content": [completed]})

    if response.get("expired_sign_in"):
        emit(
            type="assistant",
            session_id=thread,
            error="authentication_failed",
            message={"content": [{"type": "text", "text": response["text"]}]},
        )
        emit(
            type="result", session_id=thread, subtype="success", is_error=True,
            result=response["text"], usage={"input_tokens": 4, "output_tokens": 1},
        )
        sys.exit(1)

    if response.get("failed_write"):
        result = {
            "type": "tool_result",
            "tool_use_id": "write-1",
            "is_error": True,
            "content": "fixture-private-error",
        }
        emit(type="user", session_id=thread, message={"content": [result]})

    if response.get("nested_text"):
        emit(
            type="assistant", session_id=thread, parent_tool_use_id="private-parent",
            message={"content": [{"type": "text", "text": "fixture-private-child"}]},
        )
        emit(
            type="stream_event", session_id=thread, parent_tool_use_id="private-parent",
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "fixture-private-delta"}},
        )

    emit(type="assistant", session_id=thread, message={"content": [{"type": "text", "text": response["text"]}]})
    if response.get("disconnect"):
        return

    if response.get("wait_for_stop"):
        time.sleep(45)
        raise TimeoutError("Expected the Claude fixture to be stopped")

    result = {
        "type": "result", "session_id": thread, "subtype": "success", "is_error": response["failed"],
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }
    if "total_cost_usd" in response:
        result["total_cost_usd"] = response["total_cost_usd"]

    if response.get("denied_write"):
        result["permission_denials"] = [{
            "tool_name": "Write",
            "tool_use_id": "write-1",
            "tool_input": {"file_path": "fixture-private.txt", "content": "fixture-private-content"},
        }]

    emit(**result)


def command_preview(fields):
    item = {"type": "commandExecution", "id": "command", "status": "inProgress", "processId": "54017"}
    emit(method="item/started", params={**fields, "item": item})
    scope = {**fields, "itemId": item["id"]}

    for value in ("", "", "fixture-private-input"):
        emit(
            method="item/commandExecution/terminalInteraction",
            params={**scope, "processId": item["processId"], "stdin": value},
        )

    output = "fixture-private-output"
    emit(method="item/commandExecution/outputDelta", params={**scope, "delta": output + "\x1b[31m"})
    item.update(status="completed", aggregatedOutput=output, exitCode=0)
    emit(method="item/completed", params={**fields, "item": item})


def request_mcp_format(fields, encoding):
    item = {
        "type": "mcpToolCall", "id": "format-call", "status": "inProgress",
        "server": "fixture-tools", "tool": "format",
    }
    emit(method="item/started", params={**fields, "item": item})
    schema = {
        "type": "object",
        "required": ["format", "compact"],
        "properties": {
            "format": {
                "type": "string",
                "oneOf": [
                    {"const": "plain", "title": "Plain text"},
                    {"const": "private-format", "title": "Private report layout"},
                ],
            },
            "compact": {"type": "boolean"},
        },
    }
    if encoding in ("optional", "defaults"):
        schema["required"] = ["format"]
        if encoding == "defaults":
            schema["properties"]["format"]["default"] = "plain"
            schema["properties"]["compact"]["default"] = True
    elif encoding == "empty":
        del schema["required"]

    if encoding in ("array", "dialect"):
        choices = schema["properties"]["format"]["oneOf"]
        schema["properties"]["format"] = {
            "type": "array",
            "items": {"anyOf": choices},
            "minItems": 1,
        }
        if encoding == "dialect":
            schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
            schema["required"] = ["format"]
            schema["properties"]["format"]["default"] = ["plain"]
            schema["properties"]["compact"]["default"] = True

    if encoding == "enumNames":
        schema["properties"]["format"] = {
            "type": "string",
            "title": "Private file format",
            "enum": ["plain", "private-format"],
            "enumNames": ["Plain text", "Private report layout"],
        }
        schema["properties"]["compact"]["description"] = "Hide private rows"

    if encoding == "integer":
        schema["required"].append("offset")
        schema["properties"]["offset"] = {
            "type": "integer", "minimum": -1.0, "maximum": 1.0, "title": "Private row offset",
        }

    emit(
        id=73, method="mcpServer/elicitation/request",
        params={
            **fields, "mode": "form", "serverName": item["server"],
            "message": "Choose private layout.", "requestedSchema": schema,
        },
    )
    response = json.loads(next(sys.stdin))
    expected = {"action": "accept", "content": {"format": "private-format", "compact": False}}
    if encoding in ("array", "dialect"):
        expected["content"]["format"] = ["plain", "private-format"]

    if encoding in ("optional", "defaults", "dialect"):
        del expected["content"]["compact"]
    elif encoding == "empty":
        expected["content"] = {}

    if encoding == "integer":
        expected["content"]["offset"] = 0
        content = response["result"]["content"]
        if type(content["offset"]) is not int or content["compact"] is not False:
            raise ValueError("MCP integer and Boolean answers must keep their JSON types")

    if response.get("id") != 73 or response.get("result") != expected:
        raise ValueError("Incorrect MCP form response")

    emit(method="serverRequest/resolved", params={"threadId": fields["threadId"], "requestId": 73})
    item["status"] = "completed"
    emit(method="item/completed", params={**fields, "item": item})


def request_worker_answers(fields, *, withdraw):
    questions = [
        {
            "id": "mode", "header": "Mode", "question": "Which mode?",
            "options": [
                {"label": "Details", "description": "List main points"},
                {"label": "  Details ", "description": "Include examples"},
            ],
        },
        {"id": "source", "header": "Source", "question": "Which file?", "options": None},
    ]
    emit(
        id=72, method="item/tool/requestUserInput",
        params={**fields, "itemId": "worker-form", "questions": questions},
    )
    if withdraw:
        release = Path(os.environ["DELEGATION_FIXTURE"]) / "withdraw-question"
        deadline = time.monotonic() + 15

        while not release.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("Worker review did not open")

            time.sleep(0.01)

        emit(method="serverRequest/resolved", params={"threadId": fields["threadId"], "requestId": 72})

        return True

    response = json.loads(next(sys.stdin))
    if response.get("method") == "turn/interrupt":
        interrupt(response, fields["threadId"], fields["turnId"])
        return False

    expected = {
        "mode": {"answers": ["  Details "]},
        "source": {"answers": ["  notes\u00a0file.txt  "]},
    }
    if response.get("id") != 72 or response.get("result") != {"answers": expected}:
        raise ValueError("Incorrect worker form response")

    emit(method="serverRequest/resolved", params={"threadId": fields["threadId"], "requestId": 72})

    return True


def request_file_change(fields, *, revision):
    """A deterministic native approval with one fixed path and controlled revisions."""
    if Path.cwd() != Path(os.environ["DELEGATION_FIXTURE"]) / "workspace":
        raise ValueError("Expected the disposable delegation workspace")

    target = Path.cwd() / "worker-example.txt"
    change = {"path": str(target), "kind": {"type": "add"}, "diff": "+draft\n"}
    item = {"type": "fileChange", "id": "edit", "status": "inProgress", "changes": [change]}
    emit(method="item/started", params={**fields, "item": item})
    change["diff"] = "+reviewed\n"
    scope = {**fields, "itemId": item["id"]}
    emit(method="item/fileChange/patchUpdated", params={**scope, "changes": [change]})
    approval = {**scope, "startedAtMs": 1710000000000}
    if revision == "conflicting":
        approval["patch"] = "+unreviewed replacement\n"

    emit(id=71, method="item/fileChange/requestApproval", params=approval)
    if revision == "pending":
        release = Path(os.environ["DELEGATION_FIXTURE"]) / "revise-pending"
        deadline = time.monotonic() + 15

        while not release.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("Review did not open")

            time.sleep(0.01)

        change["diff"] = "+late replacement\n"
        emit(method="item/fileChange/patchUpdated", params={**scope, "changes": [change]})

    decision = json.loads(next(sys.stdin))
    if decision.get("method") == "turn/interrupt":
        interrupt(decision, fields["threadId"], fields["turnId"])
        return False

    if decision.get("id") != 71:
        raise ValueError("Unexpected decision ID")

    if decision["result"] == {"decision": "decline"}:
        return False

    if decision["result"] != {"decision": "accept"}:
        raise ValueError("Expected a one-time decision")

    with target.open("x", encoding="utf-8") as output:
        output.write("reviewed\n")

    emit(method="serverRequest/resolved", params={"threadId": fields["threadId"], "requestId": 71})
    item["status"] = "completed"
    emit(method="item/completed", params={**fields, "item": item})
    patch = (
        "diff --git a/worker-example.txt b/worker-example.txt\n"
        "new file mode 100644\n"
        "index 0000000000000000000000000000000000000000..8f1188e8bde9a1f689e8575eea578c4ed46e7f8e\n"
        "--- /dev/null\n+++ b/worker-example.txt\n"
        "@@ -0,0 +1 @@\n+reviewed\n"
    )
    emit(method="turn/diff/updated", params={**fields, "diff": patch})

    return True


def interrupt(request, thread, turn):
    params = request["params"]
    if params["threadId"] != thread or params["turnId"] != turn:
        raise ValueError("Unexpected interruption target")

    emit(id=request["id"], result={})
    emit(method="turn/completed", params={"threadId": thread, "turn": {"id": turn, "status": "interrupted"}})
    emit(method="thread/status/changed", params={"threadId": thread, "status": {"type": "idle"}})


def codex():
    model = "gpt-5.6-terra"
    remote_status_enabled = False

    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        params = request.get("params", {})
        if method == "initialized":
            continue

        if method == "initialize":
            remote_status_enabled = "remoteControl/status/changed" not in params["capabilities"]["optOutNotificationMethods"]
            version = os.environ.get("DELEGATION_CODEX_VERSION", "0.144.1")
            result = {
                "userAgent": f"codex/{version}", "codexHome": "/fixture",
                "platformFamily": "unix", "platformOs": "linux",
            }
        elif method == "account/read":
            if params != {"refreshToken": False}:
                raise ValueError("Unexpected account request")

            result = {"account": {"type": "chatgpt", "planType": "plus", "email": "fixture@example.invalid"}}
        elif method == "account/rateLimits/read":
            if request.get("params") != {}:
                raise ValueError("Unexpected usage parameters")

            marker = Path(os.environ["DELEGATION_FIXTURE"]) / "usage-reads"

            with marker.open("a", encoding="utf-8") as output:
                output.write("read\n")

            count = len(marker.read_text(encoding="utf-8").splitlines())
            result = {
                "rateLimits": {"primary": {"usedPercent": 18 if count == 1 else 37}},
                "rateLimitsByLimitId": {
                    "private-key": {"limitName": "private-name", "secondary": {"usedPercent": 51}},
                },
            }
        elif method == "account/workspaceMessages/read":
            if request.get("params") is not None:
                raise ValueError("Unexpected message parameters")

            result = {"featureEnabled": True, "messages": [
                {"messageId": "private", "messageType": "headline", "messageBody": "<b>Office hours</b>"},
                {"messageId": "old", "messageType": "announcement", "messageBody": "Expired", "archivedAt": 0},
            ]}
        elif method == "fuzzyFileSearch":
            if params["roots"] != [str(Path.cwd())]:
                raise ValueError("Unexpected file search root")

            matches = {"notes": ["résumé notes.md"], "diagram": ["diagram.txt", "図.md"]}
            result = {"files": [
                {
                    "root": str(Path.cwd()), "path": name, "match_type": "file",
                    "file_name": name, "score": 100 - rank, "indices": [],
                }
                for rank, name in enumerate(matches[params["query"]])
            ]}
        elif method == "config/read":
            disabled = (
                "apps", "goals", "hooks", "in_app_browser", "memories", "multi_agent",
                "multi_agent_v2", "plugins", "remote_plugin", "skill_env_var_dependency_prompt",
                "skill_mcp_dependency_install",
                "shell_tool", "unified_exec", "shell_snapshot",
            )
            result = {"config": {
                "approval_policy": "never", "sandbox_mode": "read-only",
                "web_search": "disabled", "features": dict.fromkeys(disabled, False),
            }}
        elif method == "model/list":
            modalities = ["text"] if os.environ.get("DELEGATION_TEXT_ONLY") == "1" else ["text", "image"]
            result = {"data": [{
                "id": model,
                "inputModalities": modalities,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "low"}, {"reasoningEffort": "high"},
                ],
            }]}
        elif method in ("thread/start", "thread/resume"):
            if os.environ.get("DELEGATION_TEXT_ONLY") == "1":
                (Path(os.environ["DELEGATION_FIXTURE"]) / "unexpected-thread").touch()

            resumed = method == "thread/resume"
            thread = params["threadId"] if resumed else str(uuid.uuid4())
            settings = params
            sandbox = {"type": "readOnly", "networkAccess": False}
            if params.get("sandbox") != "read-only":
                sandbox.update(
                    type="workspaceWrite", writableRoots=[params["cwd"]],
                    excludeSlashTmp=True, excludeTmpdirEnvVar=True,
                )

            result = {
                "thread": {"id": thread, "cwd": params["cwd"], "status": {"type": "idle"},
                           "ephemeral": params.get("ephemeral", False)},
                "cwd": params["cwd"], "approvalPolicy": params["approvalPolicy"],
                "approvalsReviewer": params.get("approvalsReviewer"), "sandbox": sandbox,
                "model": params["model"], "modelProvider": params["modelProvider"],
            }
        elif method == "turn/start":
            turn = str(uuid.uuid4())
            if os.environ.get("DELEGATION_DROP_BEFORE_ACK") == "1":
                reply("codex", thread, resumed, params["input"][0]["text"], acknowledged=False)
                return

            emit(id=request["id"], result={"turn": {"id": turn, "status": "inProgress"}})
            emit(method="thread/status/changed", params={"threadId": thread, "status": {"type": "active"}})
            response = reply(
                "codex", thread, resumed, params["input"][0]["text"],
                arguments=sys.argv[1:], settings=settings, turn=params, turn_id=turn, acknowledged=True,
            )
            item = {"type": "agentMessage", "id": "reply", "text": ""}
            fields = {"threadId": thread, "turnId": turn}
            if response.get("extra_permissions"):
                private = Path.cwd() / "private-fixture-path"
                emit(id=76, method="item/permissions/requestApproval", params={
                    **fields, "itemId": "worker-permission", "cwd": str(Path.cwd()),
                    "reason": "private-fixture-reason", "startedAtMs": 1,
                    "permissions": {"fileSystem": {"write": [str(private)]}},
                })
                decision = json.loads(next(sys.stdin))
                if decision.get("id") != 76 or decision.get("result") != {"permissions": {}}:
                    raise ValueError("Expected an empty permissions response for request 76")

                (Path(os.environ["DELEGATION_FIXTURE"]) / "empty-permissions").touch()
                # Let the supervisor close the transport after recording the denial.
                # Exiting here races that decision with an unrelated child exit.
                continue

            if response.get("preview"):
                command_preview(fields)

            if response.get("declined_change"):
                change = {"path": "fixture-private.txt", "kind": {"type": "add"}, "diff": "+fixture-private\n"}
                edit = {"type": "fileChange", "id": "declined", "status": "inProgress", "changes": [change]}
                emit(method="item/started", params={**fields, "item": edit})
                edit["status"] = "declined"
                emit(method="item/completed", params={**fields, "item": edit})

            if response.get("completed_plan") is not None:
                plan = {"type": "plan", "id": "plan-1", "text": ""}
                emit(method="item/started", params={**fields, "item": plan})
                emit(method="item/plan/delta", params={
                    **fields, "itemId": plan["id"], "delta": "Superseded plan fragment",
                })
                plan["text"] = response["completed_plan"]
                emit(method="item/completed", params={**fields, "item": plan})

            if response.get("wait_for_stop") or response.get("disconnect"):
                if response["text"]:
                    emit(method="item/started", params={**fields, "item": item})
                    emit(
                        method="item/agentMessage/delta",
                        params={**fields, "itemId": item["id"], "delta": response["text"]},
                    )

                if response.get("overlap_command"):
                    command_preview(fields)

                if response.get("disconnect"):
                    return

                continue

            if response.get("remote_status"):
                if not remote_status_enabled:
                    raise ValueError("The client opted out of remote status")

                for status in ("disabled", "connecting", "connected", "connected", "errored", "disabled"):
                    emit(method="remoteControl/status/changed", params={
                        "status": status, "serverName": "private-remote-host",
                        "installationId": "private-remote-install", "environmentId": "private-remote-environment",
                    })

            if response.get("setup_notice"):
                for _ in range(2):
                    emit(method="windowsSandbox/setupCompleted", params={
                        "mode": "unelevated", "success": False, "error": "fixture-private-setup",
                    })

            if response.get("request_format"):
                request_mcp_format(fields, response["request_format"])

            if response.get("request_answers") and not request_worker_answers(fields, withdraw=response["withdraw"]):
                continue

            if response.get("request_edit") and not request_file_change(fields, revision=response.get("revision")):
                continue

            if response.get("reported_diff") is not None:
                emit(method="turn/diff/updated", params={**fields, "diff": response["reported_diff"]})

            emit(method="item/started", params={**fields, "item": item})
            item["text"] = response["text"]
            emit(method="item/completed", params={**fields, "item": item})
            usage = {
                "inputTokens": 11, "outputTokens": 2, "cachedInputTokens": 0,
                "reasoningOutputTokens": 1, "totalTokens": 13,
            }
            emit(method="thread/tokenUsage/updated", params={
                **fields, "tokenUsage": {"last": usage, "total": usage, "modelContextWindow": 128000},
            })
            outcome = {"id": turn, "status": "completed"}
            if response["failed"]:
                outcome["status"] = "failed"
                outcome["error"] = {"codexErrorInfo": "other", "message": "Private fixture failure details"}

            emit(method="turn/completed", params={"threadId": thread, "turn": outcome})
            emit(method="thread/status/changed", params={"threadId": thread, "status": {"type": "idle"}})
            continue
        elif method == "turn/steer":
            if params["threadId"] != thread or params["expectedTurnId"] != turn:
                raise ValueError("Unexpected steering target")

            reply("codex", thread, resumed, params["input"][0]["text"], steer=params)
            result = {"turnId": turn}
        elif method == "turn/interrupt":
            interrupt(request, thread, turn)
            continue
        else:
            raise ValueError("Unexpected App Server method")

        emit(id=request["id"], result=result)


if __name__ == "__main__":
    if sys.argv[1] == "app-server":
        codex()
    else:
        claude(sys.argv[1:])
