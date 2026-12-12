package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "app-server" {
		if err := runFakeCodex(); err != nil {
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// Each fixture uses the actual child-process and JSONL paths. The inherited
// test binary's App Server branch is deterministic and has no provider access.
func fakeEnvironment(t *testing.T) (string, string) {
	t.Helper()
	bin := t.TempDir()
	workspace := t.TempDir()
	state := filepath.Join(t.TempDir(), "provider-state")
	fixture := "codex"
	if runtime.GOOS == "windows" {
		fixture += ".exe"
	}
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(executable)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bin, fixture), data, 0o700); err != nil {
		t.Fatal(err)
	}
	original, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(workspace); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.Chdir(original); err != nil {
			t.Error(err)
		}
	})
	t.Setenv("PATH", bin)
	return workspace, state
}

func scriptedTurn(t *testing.T, start inputMessage, controls func(outputMessage) (*inputMessage, bool)) []outputMessage {
	t.Helper()
	input, inputWriter := io.Pipe()
	result, outputWriter := io.Pipe()
	done := make(chan struct{})
	ctx, stop := context.WithTimeout(context.Background(), 8*time.Second)
	defer stop()
	defer input.Close()
	defer inputWriter.Close()
	defer result.Close()
	defer outputWriter.Close()
	go func() {
		defer close(done)
		defer outputWriter.Close()
		stream := &outputStream{encoder: json.NewEncoder(outputWriter)}
		stream.write(run(ctx, input, stream))
	}()
	encoder := json.NewEncoder(inputWriter)
	if err := encoder.Encode(start); err != nil {
		t.Fatal(err)
	}

	var messages []outputMessage
	decoder := json.NewDecoder(result)
	for {
		var message outputMessage
		if err := decoder.Decode(&message); err != nil {
			if !errors.Is(err, io.EOF) {
				t.Fatal(err)
			}
			break
		}
		messages = append(messages, message)
		if next, closeInput := controls(message); next != nil {
			if err := encoder.Encode(next); err != nil {
				t.Fatal(err)
			}
		} else if closeInput {
			_ = inputWriter.Close()
		}
	}
	<-done
	return messages
}

func checkEvents(t *testing.T, messages []outputMessage, status string, types ...string) {
	t.Helper()
	var seen []string
	for _, message := range messages {
		seen = append(seen, message.Type)
	}
	if !slices.Equal(seen, types) || messages[len(messages)-1].Status != status {
		t.Fatalf("got %+v, want %v ending in %s", messages, types, status)
	}
}

func TestBridgeStreamsAndResumesReadOnlyThread(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "stream and steer", StateDir: state, ReadOnly: true, Reasoning: "low"}
	steerOnDelta := func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "delta" {
			return &inputMessage{Operation: "steer", Text: "Please inspect the interface."}, false
		}
		return nil, false
	}
	first := scriptedTurn(t, start, steerOnDelta)
	checkEvents(t, first, "success", "thread", "tool", "tool", "delta", "usage", "done")
	if first[0].Thread != "thread-fixture" || first[1].Text != "Plan update\n- [pending] Inspect workspace" || first[2].Text != "Diff update\n+example" || first[3].Text != "draft" || *first[4].Input != 11 || *first[4].Output != 2 {
		t.Fatalf("unexpected streamed events: %+v", first)
	}

	start.Thread = first[0].Thread
	start.Prompt = "resume with no deltas"
	second := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, second, "success", "thread", "delta", "usage", "done")
	if second[1].Text != "final answer" {
		t.Fatalf("completed text was not projected: %+v", second)
	}
}

func TestBridgeForwardsApprovalAndCancelsOnEOF(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "request approval", StateDir: state}
	approval := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "approval" {
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		}
		return nil, false
	})
	checkEvents(t, approval, "success", "thread", "tool", "approval", "done")
	if !strings.HasSuffix(approval[2].Text, "\n\npwd") {
		t.Fatalf("approval did not include the exact command: %+v", approval[2])
	}

	start.Prompt = "wait for cancel"
	cancelled := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		return nil, message.Type == "delta"
	})
	checkEvents(t, cancelled, "cancelled", "thread", "delta", "done")
}

func TestBridgeDoesNotResumeAnUnknownTurn(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "disconnect", StateDir: state}
	noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
	unknown := scriptedTurn(t, start, noControl)
	checkEvents(t, unknown, "unknown", "thread", "done")
	start.Thread = unknown[0].Thread
	start.Prompt = "resume with no deltas"
	checkEvents(t, scriptedTurn(t, start, noControl), "failure", "done")
}

func TestReadOnlyBridgeRejectsInheritedMCP(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv("AGENTS_CODEX_FIXTURE_MCP", "enabled")
	start := inputMessage{Version: 1, Operation: "start", Prompt: "inspect files", StateDir: state, ReadOnly: true}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "done")
}

type fakeRequest struct {
	ID     uint64          `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
	Result json.RawMessage `json:"result"`
}

type fakeEnvelope struct {
	ID     *uint64 `json:"id,omitempty"`
	Method string  `json:"method,omitempty"`
	Params any     `json:"params,omitempty"`
	Result any     `json:"result,omitempty"`
}

func runFakeCodex() error {
	var request fakeRequest
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	response := func(result any) { _ = encoder.Encode(fakeEnvelope{ID: &request.ID, Result: result}) }
	notice := func(method string, params any) { _ = encoder.Encode(fakeEnvelope{Method: method, Params: params}) }
	const threadID, turnID, itemID = "thread-fixture", "turn-fixture", "item-fixture"
	terminalNotice := func(status string) {
		notice("turn/completed", map[string]any{"threadId": threadID, "turn": map[string]string{"id": turnID, "status": status}})
		notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "idle"}})
	}
	itemNotice := func(method, itemType, status, text string) {
		notice(method, map[string]any{"threadId": threadID, "turnId": turnID, "item": map[string]string{"id": itemID, "type": itemType, "status": status, "text": text}})
	}
	readOnly := slices.Contains(os.Args, `sandbox_mode="read-only"`)
	if readOnly {
		for _, override := range []string{`approval_policy="never"`, `mcp_servers={}`, `plugins={}`, `features.apps=false`, `features.hooks=false`, `features.multi_agent=false`, `features.goals=false`, `web_search="disabled"`} {
			if !slices.Contains(os.Args, override) {
				return errors.New("read-only startup override was missing")
			}
		}
	}
	prompt := ""
	workspace := ""
	resumed := false
	for {
		request = fakeRequest{}
		if err := decoder.Decode(&request); err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
		switch request.Method {
		case "initialize":
			response(map[string]string{"userAgent": "codex/0.144.1", "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"})
		case "initialized":
		case "config/read":
			features := make(map[string]bool)
			for _, name := range []string{"apps", "goals", "hooks", "in_app_browser", "memories", "multi_agent", "multi_agent_v2", "plugins", "remote_plugin", "skill_env_var_dependency_prompt", "skill_mcp_dependency_install"} {
				features[name] = false
			}
			config := map[string]any{"approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled", "features": features}
			if os.Getenv("AGENTS_CODEX_FIXTURE_MCP") != "" {
				config["mcp_servers"] = map[string]any{"enabled-fixture": map[string]bool{"enabled": true}}
			}
			response(map[string]any{"config": config})
		case "model/list":
			model := map[string]any{"id": appserversupervisor.PinnedModel, "supportedReasoningEfforts": []map[string]string{{"reasoningEffort": appserversupervisor.PinnedReasoningEffort}, {"reasoningEffort": "low"}}}
			response(map[string]any{"data": []any{model}})
		case "thread/start", "thread/resume":
			resumed = request.Method == "thread/resume"
			var params struct {
				ThreadID string `json:"threadId"`
				Cwd      string `json:"cwd"`
				Sandbox  string `json:"sandbox"`
				Approval string `json:"approvalPolicy"`
				Reviewer string `json:"approvalsReviewer"`
				Model    string `json:"model"`
				Provider string `json:"modelProvider"`
			}
			if json.Unmarshal(request.Params, &params) != nil || (resumed && params.ThreadID != threadID) {
				return errors.New("incorrect thread correlation")
			}
			if readOnly && (params.Sandbox != "read-only" || params.Approval != "never") {
				return errors.New("incorrect read-only thread policy")
			}
			workspace = params.Cwd
			sandbox := map[string]any{"type": "readOnly", "networkAccess": false}
			if !readOnly {
				sandbox = map[string]any{"type": "workspaceWrite", "writableRoots": []string{params.Cwd}, "networkAccess": false, "excludeSlashTmp": true, "excludeTmpdirEnvVar": true}
			}
			thread := map[string]any{"id": threadID, "cwd": params.Cwd, "status": map[string]string{"type": "idle"}}
			response(map[string]any{"thread": thread, "cwd": params.Cwd, "approvalPolicy": params.Approval, "approvalsReviewer": params.Reviewer, "sandbox": sandbox, "model": params.Model, "modelProvider": params.Provider})
		case "turn/start":
			var params struct {
				Input []struct {
					Text string `json:"text"`
				} `json:"input"`
				Sandbox struct {
					Type    string `json:"type"`
					Network bool   `json:"networkAccess"`
				} `json:"sandboxPolicy"`
				Approval string `json:"approvalPolicy"`
				Effort   string `json:"effort"`
			}
			if json.Unmarshal(request.Params, &params) != nil || len(params.Input) != 1 || params.Sandbox.Network {
				return errors.New("invalid turn policy")
			}
			if readOnly && (params.Sandbox.Type != "readOnly" || params.Approval != "never") {
				return errors.New("incorrect read-only turn policy")
			}
			prompt = params.Input[0].Text
			if (prompt == "stream and steer" || prompt == "resume with no deltas") && params.Effort != "low" {
				return errors.New("unsupported or unretained reasoning selection")
			}
			if prompt == "resume with no deltas" && !resumed {
				return errors.New("turn was not resumed")
			}
			if prompt == "disconnect" {
				return nil
			}
			response(map[string]any{"turn": map[string]string{"id": turnID, "status": "inProgress"}})
			notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "active"}})
			if prompt == "request approval" {
				itemNotice("item/started", "commandExecution", "inProgress", "")
				id := uint64(0)
				_ = encoder.Encode(fakeEnvelope{ID: &id, Method: "item/commandExecution/requestApproval", Params: map[string]any{"threadId": threadID, "turnId": turnID, "itemId": itemID, "command": "pwd", "cwd": workspace}})
				continue
			}
			if prompt == "stream and steer" {
				notice("turn/plan/updated", map[string]any{"threadId": threadID, "turnId": turnID, "plan": []map[string]string{{"step": "Inspect workspace", "status": "pending"}}})
				notice("turn/diff/updated", map[string]string{"threadId": threadID, "turnId": turnID, "diff": "+example"})
			}
			itemNotice("item/started", "agentMessage", "", "")
			if prompt == "resume with no deltas" {
				itemNotice("item/completed", "agentMessage", "", "final answer")
				noticeUsage(notice, threadID, turnID)
				terminalNotice("completed")
			} else {
				notice("item/agentMessage/delta", map[string]string{"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": "draft"})
			}
		case "turn/steer":
			var params struct {
				ExpectedTurnID string `json:"expectedTurnId"`
			}
			if json.Unmarshal(request.Params, &params) != nil || params.ExpectedTurnID != turnID {
				return errors.New("incorrect steering correlation")
			}
			response(map[string]string{"turnId": turnID})
			itemNotice("item/completed", "agentMessage", "", "draft")
			noticeUsage(notice, threadID, turnID)
			terminalNotice("completed")
		case "turn/interrupt":
			response(struct{}{})
			terminalNotice("interrupted")
		case "":
			var result struct {
				Decision string `json:"decision"`
			}
			if prompt != "request approval" || request.ID != 0 || json.Unmarshal(request.Result, &result) != nil || result.Decision != "accept" {
				return errors.New("uncorrelated approval decision")
			}
			notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": request.ID})
			itemNotice("item/completed", "commandExecution", "completed", "")
			terminalNotice("completed")
		default:
			return errors.New("unexpected request method")
		}
	}
}

func noticeUsage(notice func(string, any), threadID, turnID string) {
	usage := map[string]int{"inputTokens": 11, "outputTokens": 2, "cachedInputTokens": 0, "reasoningOutputTokens": 1, "totalTokens": 13}
	notice("thread/tokenUsage/updated", map[string]any{
		"threadId": threadID, "turnId": turnID, "tokenUsage": map[string]any{"last": usage, "total": usage, "modelContextWindow": 128000},
	})
}
