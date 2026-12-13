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

const (
	actionExpected = "Orchard\n2025-01-01T00:00:00Z"
	actionRename   = "Orchard review"
	actionMarker   = "AGENTS_CODEX_FIXTURE_ACTION"
)

type actionFixture struct {
	IncludeDescendants bool   `json:"include_descendants,omitempty"`
	Version            int    `json:"v"`
	Operation          string `json:"op"`
	Thread             string `json:"thread"`
	Action             string `json:"action"`
	Expected           string `json:"expected"`
	Name               string `json:"name,omitempty"`
	Search             string `json:"search,omitempty"`
	Cursor             string `json:"cursor,omitempty"`
}

func actionFrame(action string) actionFixture {
	request := actionFixture{
		IncludeDescendants: action == "archive",
		Version:            1, Operation: "thread_action", Thread: fixtureThreadID,
		Action: action, Expected: actionExpected, Search: "Orch", Cursor: fixtureNativeThreadCursor,
	}
	if action == "rename" {
		request.Name = actionRename
	}
	return request
}

func testAction(t *testing.T, action string) outputMessage {
	t.Helper()
	events := scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(actionFrame(action))
	}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	if len(events) != 1 || events[0].Type != "done" {
		t.Fatalf("expected one terminal event, received %+v", events)
	}
	return events[0]
}

func TestThreadActionRequiresExplicitClosedRequest(t *testing.T) {
	raw, err := json.Marshal(actionFrame("archive"))
	if err != nil {
		t.Fatal(err)
	}
	frame := string(raw)
	prefix := strings.TrimSuffix(frame, "}")
	for _, invalid := range []string{
		strings.Replace(frame, `"include_descendants":true,`, "", 1),
		strings.Replace(frame, "true", "false", 1),
		strings.Replace(frame, "true", `"true"`, 1),
		strings.Replace(frame, "archive", "restore", 1),
		prefix + `,"state_dir":"/unused"}`,
		prefix + `,"section":"threads"}`,
		prefix + `,"thread":"substitute"}`,
		prefix + `,"Action":"rename"}`,
		prefix + `,"name":""}`,
		prefix + `,"prompt":"unrelated"}`,
		strings.Replace(frame, `"v":1`, `"v":2`, 1),
		strings.Replace(frame, "thread_action", "inspect", 1),
		strings.Replace(frame, "thread_action", "start", 1),
		strings.Replace(frame, "archive", "delete", 1),
		strings.Replace(frame, "archive", "rename", 1),
		strings.Replace(frame, `"Orch"`, "null", 1),
		frame + frame,
	} {
		if _, _, err := decodeInitialFrame([]byte(invalid)); err == nil {
			t.Errorf("accepted invalid action %s", invalid)
		}
	}
}

func TestThreadActionAcknowledgesOnlyReviewedTarget(t *testing.T) {
	_, state := fakeEnvironment(t)
	for _, action := range []string{"rename", "archive", "restore"} {
		t.Run(action, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "mutation")
			t.Setenv(actionMarker, marker)
			t.Setenv(fixtureInspectionMode, "thread-action-"+action)
			result := testAction(t, action)
			if result.Status != "success" || result.ID != action || result.Thread != fixtureThreadID || result.Text != "" {
				t.Fatalf("unexpected action acknowledgment: %+v", result)
			}
			writes, err := os.ReadFile(marker)
			if err != nil || string(writes) != action {
				t.Fatalf("wrong write count: %q %v", writes, err)
			}
		})
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("provider metadata action opened continuation state")
	}
}

func TestThreadActionNeverRetriesOrReportsUnverifiedSuccess(t *testing.T) {
	fakeEnvironment(t)
	for _, scenario := range []string{"wrong-workspace", "new-title", "running", "lost-reply", "wrong-notice"} {
		t.Run(scenario, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "mutation")
			t.Setenv(actionMarker, marker)
			t.Setenv(fixtureInspectionMode, "thread-action-"+scenario)
			result := testAction(t, "archive")
			writes, err := os.ReadFile(marker)
			if scenario == "lost-reply" || scenario == "wrong-notice" {
				if err != nil || string(writes) != "archive" || result.Status != "unknown" {
					t.Fatalf("uncertain action: %q %v %+v", writes, err, result)
				}
			} else if !errors.Is(err, os.ErrNotExist) || result.Status != "failure" {
				t.Fatalf("unverified action: %q %v %+v", writes, err, result)
			}
			if result.ID != "" || result.Thread != "" || strings.Contains(result.Text, "Orchard") {
				t.Fatal("unexpected action details in failure")
			}
		})
	}
}

func TestThreadActionCancellationDistinguishesPossibleDelivery(t *testing.T) {
	fakeEnvironment(t)
	for _, stage := range []string{"before-write", "after-write"} {
		t.Run(stage, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "action")
			t.Setenv(actionMarker, marker)
			t.Setenv(fixtureInspectionMode, "thread-action-"+stage)
			events := scriptedTurnWithInput(t, func(writer io.Writer) error {
				encoder := json.NewEncoder(writer)
				if err := encoder.Encode(actionFrame("archive")); err != nil {
					return err
				}
				if err := waitForFixtureMarker(marker + ".ready"); err != nil {
					return err
				}
				return encoder.Encode(inputMessage{Operation: "cancel"})
			}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
			writes, err := os.ReadFile(marker)
			if stage == "before-write" {
				checkEvents(t, events, "cancelled", "done")
				if !errors.Is(err, os.ErrNotExist) {
					t.Fatal("dispatched a cancelled change")
				}
			} else {
				checkEvents(t, events, "unknown", "done")
				if err != nil || string(writes) != "archive" {
					t.Fatal("lost or repeated the uncertain change")
				}
			}
		})
	}
}

func runFakeThreadAction(mode string) error {
	workspace, err := os.Getwd()
	if err != nil {
		return err
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return err
	}
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	var request fakeRequest
	if err := decoder.Decode(&request); err != nil || request.Method != "initialize" {
		return errors.New("expected initialize")
	}
	identity := map[string]string{"userAgent": "codex/0.144.1", "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"}
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: identity}); err != nil {
		return err
	}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialized" {
		return errors.New("expected initialized")
	}
	action := "archive"
	method, notice := "thread/archive", "thread/archived"
	if mode == "restore" {
		action, method, notice = "restore", "thread/unarchive", "thread/unarchived"
	} else if mode == "rename" {
		action, method, notice = "rename", "thread/name/set", "thread/name/updated"
	}
	thread := map[string]any{
		"id": fixtureThreadID, "cwd": workspace, "name": "Orchard", "updatedAt": 1735689600,
		"status": map[string]string{"type": "notLoaded"}, "turns": []any{},
	}
	for _, want := range []string{"thread/list", "thread/read", method} {
		request = fakeRequest{}
		if err := decoder.Decode(&request); err != nil {
			return err
		}
		if request.Method == method {
			if err := recordThreadAction(action); err != nil {
				return err
			}
		}
		if request.Method != want {
			return errors.New("unexpected thread action sequence")
		}
		if (mode == "before-write" && want == "thread/read") || (mode == "after-write" && want == method) {
			if err := os.WriteFile(os.Getenv(actionMarker)+".ready", nil, 0600); err != nil {
				return err
			}
			if err := decoder.Decode(&request); !errors.Is(err, io.EOF) {
				return recordThreadAction("extra")
			}
			return nil
		}
		var params struct {
			Thread       string `json:"threadId"`
			Name         string `json:"name"`
			Archived     *bool  `json:"archived"`
			Cwd          string `json:"cwd"`
			Cursor       string `json:"cursor"`
			Search       string `json:"searchTerm"`
			IncludeTurns *bool  `json:"includeTurns"`
		}
		if json.Unmarshal(request.Params, &params) != nil {
			return errors.New("invalid parameters")
		}
		var result any = struct{}{}
		switch want {
		case "thread/list":
			if params.Cwd != workspace || params.Archived == nil || *params.Archived != (mode == "restore") ||
				params.Search != "Orch" || params.Cursor != fixtureNativeThreadCursor {
				return errors.New("expected reviewed list page")
			}
			if mode == "new-title" {
				thread["name"] = "Renamed elsewhere"
			}
			result = map[string]any{"data": []any{thread}, "nextCursor": nil}
		case "thread/read":
			if params.Thread != fixtureThreadID || params.IncludeTurns == nil || *params.IncludeTurns {
				return errors.New("unexpected metadata read")
			}
			thread["updatedAt"] = 1735689594
			if mode == "wrong-workspace" {
				thread["cwd"] = filepath.Dir(workspace)
			}
			if mode == "running" {
				thread["status"] = map[string]string{"type": "active"}
			}
			result = map[string]any{"thread": thread}
		default:
			if params.Thread != fixtureThreadID || params.Name != actionFrame(action).Name {
				return errors.New("wrong action target")
			}
			if mode == "lost-reply" {
				return nil
			}
			if mode == "restore" {
				result = map[string]any{"thread": thread}
			}
		}
		if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: result}); err != nil {
			return err
		}
	}
	metadata := map[string]string{"threadId": fixtureThreadID}
	if mode == "wrong-notice" {
		metadata["threadId"] = "unrelated"
	}
	if mode == "rename" {
		metadata["threadName"] = actionRename
	}
	if err := encoder.Encode(fakeEnvelope{Method: notice, Params: metadata}); err != nil {
		return err
	}
	if err := decoder.Decode(&request); !errors.Is(err, io.EOF) {
		return recordThreadAction("extra")
	}
	return nil
}

func recordThreadAction(action string) error {
	marker, err := os.OpenFile(os.Getenv(actionMarker), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	defer marker.Close()
	_, err = marker.WriteString(action)
	return err
}

func TestThreadActionShutdownDoesNotChangeWriteOutcome(t *testing.T) {
	request := appserversupervisor.ThreadActionRequest{
		Action: "archive", Thread: fixtureThreadID, IncludeDescendants: true,
	}
	for status, cause := range map[string]error{
		"success": appserversupervisor.ErrThreadActionConfirmed,
		"unknown": appserversupervisor.ErrThreadActionUnconfirmed,
		"failure": errors.New("preflight failed"),
	} {
		err := errors.Join(cause, appserversupervisor.ErrInspectionShutdownUnconfirmed)
		result := threadActionResult(request, err, nil)
		if !result.unconfirmedShutdown || result.Type != "done" || result.Status != status {
			t.Fatalf("expected %s with unconfirmed shutdown, got %+v", status, result)
		}
		if status == "success" && (result.Thread != request.Thread || result.ID != request.Action) {
			t.Fatal("confirmed change lost its identity")
		}
	}
}
