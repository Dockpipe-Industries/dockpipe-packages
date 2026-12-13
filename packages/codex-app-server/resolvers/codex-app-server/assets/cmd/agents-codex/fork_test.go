package main

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const fixtureForkMode = "AGENTS_CODEX_FIXTURE_FORK"
const fixtureForkLock = "AGENTS_CODEX_FIXTURE_FORK_LOCK"
const fixtureForkSeen = "AGENTS_CODEX_FIXTURE_FORK_SEEN"

func scriptedFork(t *testing.T, request inputMessage) []outputMessage {
	t.Helper()
	// The fork start contract is closed. Omit unrelated zero-valued fields
	// from inputMessage rather than accidentally testing their rejection.
	frame := struct {
		Version   int             `json:"v"`
		Operation string          `json:"op"`
		Prompt    string          `json:"prompt"`
		ReadOnly  bool            `json:"read_only"`
		StateDir  string          `json:"state_dir"`
		Model     string          `json:"model,omitempty"`
		Reasoning string          `json:"reasoning,omitempty"`
		Parent    json.RawMessage `json:"fork_thread"`
		Attempt   json.RawMessage `json:"fork_attempt,omitempty"`
	}{request.Version, request.Operation, request.Prompt, request.ReadOnly, request.StateDir, request.Model, request.Reasoning, request.ForkThread, request.ForkAttempt}
	return scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(frame)
	}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
}

func fixtureForkParent(request fakeRequest) (any, error) {
	mode := os.Getenv(fixtureForkMode)
	workspace, err := os.Getwd()
	if err != nil || mode == "" {
		return nil, errors.New("unexpected fork metadata request")
	}
	if request.Method == "thread/list" {
		var params struct {
			Cwd       string `json:"cwd"`
			Archived  bool   `json:"archived"`
			Limit     int    `json:"limit"`
			StateOnly bool   `json:"useStateDbOnly"`
		}
		if json.Unmarshal(request.Params, &params) != nil || params.Cwd != workspace || params.Archived || params.Limit != 32 || !params.StateOnly {
			return nil, errors.New("incorrect active fork parent scope")
		}
		if marker := os.Getenv(fixtureForkSeen); marker != "" {
			if err := os.WriteFile(marker+".list", nil, 0o600); err != nil {
				return nil, err
			}
		}
		rows := []any{}
		if mode != "archived" {
			rows = append(rows, map[string]any{"id": "thread-fixture", "cwd": workspace, "updatedAt": 1, "name": "Parent"})
		}
		return map[string]any{"data": rows, "nextCursor": nil}, nil
	}
	var params struct {
		Thread string `json:"threadId"`
		Turns  bool   `json:"includeTurns"`
	}
	if json.Unmarshal(request.Params, &params) != nil || params.Thread != "thread-fixture" || params.Turns {
		return nil, errors.New("fork requested parent history or wrong identity")
	}
	status := "idle"
	if mode == "active" {
		status = "active"
	}
	return map[string]any{"thread": map[string]any{
		"id": params.Thread, "cwd": workspace, "status": map[string]any{"type": status}, "turns": []any{},
	}}, nil
}

func fixtureForkRequest(request fakeRequest) error {
	var params struct {
		Thread    string `json:"threadId"`
		Ephemeral *bool  `json:"ephemeral"`
		Config    struct {
			Effort string `json:"model_reasoning_effort"`
		} `json:"config"`
	}
	if json.Unmarshal(request.Params, &params) != nil || params.Thread != "thread-fixture" || params.Ephemeral == nil || *params.Ephemeral || params.Config.Effort != appserversupervisor.PinnedReasoningEffort {
		return errors.New("incorrect native fork policy")
	}
	if marker := os.Getenv(fixtureForkSeen); marker != "" {
		if err := os.WriteFile(marker, nil, 0o600); err != nil {
			return err
		}
	}
	if path := os.Getenv(fixtureForkLock); path != "" {
		lock, err := acquireClaimLock(path)
		if err == nil {
			lock.Close()
			return errors.New("parent continuation was not locked during fork")
		}
	}
	if os.Getenv(fixtureForkMode) == "failure" {
		return errors.New("native fork failed")
	}
	return nil
}

func TestForkRejectsNonPlainOrAmbiguousFrames(t *testing.T) {
	// Raw frames deliberately exercise duplicate keys, aliases and explicit
	// incompatible fields that decoding into a struct would otherwise erase.
	prefix := `{"v":1,"op":"start","prompt":"Fork prompt","fork_thread":"parent"`
	for _, suffix := range []string{
		`,"thread":""}`, `,"thread":"parent"}`, `,"fork_thread":"other"}`,
		`,"Fork_Thread":"other"}`, `,"skill_id":"skill-` + strings.Repeat("a", 64) + `"}`,
		`,"review":{"type":"uncommittedChanges"}}`, `,"image":"x"}`, `,"images":[]}`,
		`,"terminal_output":false}`, `,"section":"models"}`, `,"worker":true}`,
	} {
		line := []byte(prefix + suffix)
		request, err := decodeMessage(line)
		if err == nil {
			if _, err := request.forkParent(line); err == nil {
				t.Fatalf("accepted incompatible fork: %s", line)
			}
		}
	}
	for _, value := range []string{`null`, `""`, `"../parent"`, `1`, `[]`} {
		line := []byte(`{"v":1,"op":"start","prompt":"Fork prompt","fork_thread":` + value + `}`)
		request, err := decodeMessage(line)
		if err == nil {
			if _, err := request.forkParent(line); err == nil {
				t.Fatalf("accepted fork parent %s", value)
			}
		}
	}
}

func forkEnvironment(t *testing.T) (string, string) {
	t.Helper()
	workspace, state := fakeEnvironment(t)
	canonical, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	return canonical, state
}

func TestBridgeForkPreservesParentAndPublishesDistinctResumableChild(t *testing.T) {
	workspace, state := forkEnvironment(t)
	request := inputMessage{Version: 1, Operation: "start", Prompt: "fork parent", StateDir: state}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if messages[len(messages)-1].Status != "success" {
		t.Fatalf("seed parent failed: %+v", messages)
	}
	parentPath := claimPath(state, workspace, "thread-fixture")
	parentBefore, err := os.ReadFile(parentPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(fixtureForkMode, "success")
	t.Setenv(fixtureForkLock, parentPath+".lock")
	request.ForkThread = json.RawMessage(`"thread-fixture"`)
	request.Prompt = "fork child"
	messages = scriptedFork(t, request)
	last := messages[len(messages)-1]
	if last.Status != "success" || last.Thread != "thread-child" || messages[0].Thread != "thread-child" {
		t.Fatalf("fork child not confirmed: %+v", messages)
	}
	parentAfter, err := os.ReadFile(parentPath)
	if err != nil || string(parentAfter) != string(parentBefore) {
		t.Fatalf("fork changed parent: %v", err)
	}
	childPath := claimPath(state, workspace, "thread-child")
	if _, err := readIdle(childPath); err != nil {
		t.Fatalf("child continuation missing: %v", err)
	}
	reservation, err := reserveIdle(parentPath, strings.Repeat("d", 48), request)
	if err != nil {
		t.Fatalf("fork retained parent lock: %v", err)
	}
	reservation.finish(true)
	request.ForkThread = nil
	request.Thread = "thread-child"
	request.Prompt = "fork child resume"
	messages = scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if messages[len(messages)-1].Status != "success" {
		t.Fatalf("child cannot resume: %+v", messages)
	}
}

func TestBridgeForkFailureNeverConsumesParentOrStartsFreshFallback(t *testing.T) {
	for _, mode := range []string{"failure", "same-child", "active", "archived"} {
		t.Run(mode, func(t *testing.T) {
			workspace, state := forkEnvironment(t)
			request := inputMessage{Version: 1, Operation: "start", Prompt: "fork parent", StateDir: state}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			if messages[len(messages)-1].Status != "success" {
				t.Fatal("seed parent failed")
			}
			path := claimPath(state, workspace, "thread-fixture")
			before, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			t.Setenv(fixtureForkMode, mode)
			t.Setenv(fixtureForkLock, path+".lock")
			marker := filepath.Join(t.TempDir(), "native-fork")
			t.Setenv(fixtureForkSeen, marker)
			request.ForkThread = json.RawMessage(`"thread-fixture"`)
			messages = scriptedFork(t, request)
			if _, err := os.Stat(marker + ".list"); err != nil {
				t.Fatalf("fork did not reach native parent validation: %v", err)
			}
			if mode == "failure" || mode == "same-child" {
				if _, err := os.Stat(marker); err != nil {
					t.Fatalf("fork did not reach native dispatch: %v", err)
				}
			}
			if messages[len(messages)-1].Status != "failure" {
				t.Fatalf("fork failure fell back: %+v", messages)
			}
			for _, message := range messages {
				if message.Type == "thread" || message.Type == "delta" {
					t.Fatalf("failed fork dispatched a prompt: %+v", messages)
				}
			}
			after, err := os.ReadFile(path)
			if err != nil || string(after) != string(before) {
				t.Fatalf("parent consumed: %v", err)
			}
			reservation, err := reserveIdle(path, strings.Repeat("e", 48), request)
			if err != nil {
				t.Fatalf("failed fork retained parent lock: %v", err)
			}
			reservation.finish(true)
		})
	}
}

func TestBridgeForkRejectsMismatchedOrUnverifiableParentBeforeNativeDispatch(t *testing.T) {
	for _, variant := range []string{"access", "model", "reasoning", "snapshot", "audit", "missing", "busy"} {
		t.Run(variant, func(t *testing.T) {
			workspace, state := forkEnvironment(t)
			request := inputMessage{Version: 1, Operation: "start", Prompt: "fork parent", StateDir: state}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			if messages[len(messages)-1].Status != "success" {
				t.Fatal("seed parent failed")
			}
			path := claimPath(state, workspace, "thread-fixture")
			claim, err := readIdle(path)
			if err != nil {
				t.Fatal(err)
			}
			request.ForkThread = json.RawMessage(`"thread-fixture"`)
			var held *os.File
			switch variant {
			case "access":
				request.ReadOnly = true
			case "model":
				request.Model = "different-model"
			case "reasoning":
				request.Reasoning = "low"
			case "snapshot", "audit":
				root := evidenceDirectory(state, claim.Directory)
				root = filepath.Join(root, "snapshots")
				if variant == "audit" {
					root = filepath.Join(evidenceDirectory(state, claim.Directory), "audit")
				}
				// A malformed persisted document exercises the proof validator,
				// not a provider transport or a model response.
				entries, err := os.ReadDir(root)
				if err != nil || len(entries) != 1 {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(root, entries[0].Name()), []byte(`{}`), 0o600); err != nil {
					t.Fatal(err)
				}
			case "missing":
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			case "busy":
				held, err = acquireClaimLock(path + ".lock")
				if err != nil {
					t.Fatal(err)
				}
				defer held.Close()
			}
			t.Setenv(fixtureForkMode, "success")
			marker := filepath.Join(t.TempDir(), "fork-dispatched")
			t.Setenv(fixtureForkSeen, marker)
			messages = scriptedFork(t, request)
			if messages[len(messages)-1].Status != "failure" {
				t.Fatalf("invalid parent was accepted: %+v", messages)
			}
			if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("invalid parent reached native fork: %v", err)
			}
			for _, message := range messages {
				if message.Type == "thread" || message.Type == "delta" {
					t.Fatalf("invalid parent dispatched a prompt: %+v", messages)
				}
			}
		})
	}
}

func TestForkPointOnlyAllowedOnReviewedNativeFork(t *testing.T) {
	point := "point-" + strings.Repeat("a", 64)
	const prefix = `{"v":1,"op":"start","prompt":"branch","fork_thread":"parent","fork_point":`
	for _, value := range []string{`null`, `""`, `"native-1"`, `1`, `"` + point + `","fork_point":"` + point + `"`} {
		line := []byte(prefix + value + "}")
		message, err := decodeMessage(line)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := message.forkParent(line); err == nil {
			t.Fatalf("accepted invalid selection %s", value)
		}
	}
	line := []byte(prefix + `"` + point + `"}`)
	message, err := decodeMessage(line)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := message.forkParent(line); err != nil {
		t.Fatal(err)
	}
	message.ForkThread = nil
	if _, err := message.forkPointID(); err == nil || !message.invalidControlPayload() {
		t.Fatal("selection allowed outside a native fork")
	}
}
