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

func TestReviewRejectsAmbiguousScope(t *testing.T) {
	const start = `{"v":1,"op":"start","read_only":true,"prompt":"Review","review":`
	const scope = `{"type":"uncommittedChanges"}`
	for _, line := range []string{
		start + scope + `,"read_only":false}`,
		start + scope + `,"read_only":true}`,
		start + scope + `,"terminal_output":true}`,
		start + scope + `,"image":"data"}`,
		start + scope + `,"review":` + scope + `}`,
		start + scope + `,"Review":` + scope + `}`,
		start + `null}`,
		start + `{"type":"uncommittedChanges","branch":""}}`,
		start + `{"type":"custom","instructions":"first","instructions":"second"}}`,
		start + `{"type":"baseBranch","branch":"-b"}}`,
		start + `{"type":"commit","sha":"main"}}`,
		start + `{"type":"custom","instructions":"Read","extra":null}}`,
	} {
		message, err := decodeMessage([]byte(line))
		if err == nil {
			if _, err := decodeReview([]byte(line), message); err == nil {
				t.Errorf("accepted ambiguous scope: %s", line)
			}
		}
	}
}

func TestBridgeReviewStartsAndResumesInline(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	if err := os.Mkdir(filepath.Join(workspace, ".git"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(workspace, ".git", "HEAD"), []byte("ref: refs/heads/main"), 0o600); err != nil {
		t.Fatal(err)
	}
	request := map[string]any{
		"v": 1, "op": "start", "prompt": "Local scope summary", "read_only": true,
		"state_dir": state, "reasoning": "low",
	}
	for _, scope := range []map[string]string{
		{"type": "uncommittedChanges"},
		{"type": "baseBranch", "branch": "release/stable"},
		{"type": "commit", "sha": strings.Repeat("b", 40)},
		{"type": "custom", "instructions": "Inspect the notes.\nCheck spelling."},
	} {
		request["review"] = scope
		expected, err := json.Marshal(scope)
		if err != nil {
			t.Fatal(err)
		}
		t.Setenv("AGENTS_CODEX_FIXTURE_REVIEW", string(expected))
		messages := scriptedTurnWithInput(t, func(writer io.Writer) error {
			return json.NewEncoder(writer).Encode(request)
		}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
		var text strings.Builder
		for _, message := range messages {
			if message.Type == "delta" {
				text.WriteString(message.Text)
			}
		}
		if len(messages) < 3 || messages[0].Thread != "thread-fixture" || messages[len(messages)-1].Status != "success" || text.String() != "Review result" {
			t.Fatalf("unexpected %s review: %+v", scope["type"], messages)
		}
		if messages[len(messages)-1].Thread != messages[0].Thread {
			t.Fatal("missing review continuation confirmation")
		}
		request["thread"] = messages[0].Thread
	}
}

func fixtureReview(request fakeRequest, threadID, turnID string, response func(any), notice func(string, any)) error {
	var params struct {
		Thread   string            `json:"threadId"`
		Delivery string            `json:"delivery"`
		Target   map[string]string `json:"target"`
	}
	decoder := json.NewDecoder(strings.NewReader(string(request.Params)))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&params) != nil || params.Thread != threadID || params.Delivery != "inline" {
		return errors.New("incorrect review scope")
	}
	encoded, err := json.Marshal(params.Target)
	if err != nil || string(encoded) != os.Getenv("AGENTS_CODEX_FIXTURE_REVIEW") {
		return errors.New("review target changed")
	}
	turn := map[string]string{"id": turnID, "status": "inProgress"}
	response(map[string]any{"turn": turn, "reviewThreadId": threadID})
	item := func(value map[string]string) {
		payload := map[string]any{"threadId": threadID, "turnId": turnID, "item": value}
		notice("item/started", payload)
		notice("item/completed", payload)
	}
	item(map[string]string{"type": "enteredReviewMode", "id": "entry", "review": "Scope"})
	notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "active"}})
	notice("turn/started", map[string]any{"threadId": threadID, "turn": turn})
	result := "Review result"
	if os.Getenv("AGENTS_CODEX_NO_REVIEW_RESULT") != "" {
		result = "Reviewer failed to output a response."
	}
	item(map[string]string{"type": "exitedReviewMode", "id": "exit", "review": result})
	item(map[string]string{"type": "agentMessage", "id": "review_rollout_assistant", "text": result})
	return nil
}

func TestGitReviewRequiresCheckoutBeforeClaim(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	// An empty marker also isolates this fixture from parent checkouts.
	if err := os.WriteFile(filepath.Join(workspace, ".git"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	request := map[string]any{
		"v": 1, "op": "start", "prompt": "Review", "read_only": true,
		"state_dir": state, "review": map[string]string{"type": "baseBranch", "branch": "main"},
	}
	messages := scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(request)
	}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "done")
	if !strings.Contains(messages[0].Text, "Git checkout") {
		t.Fatal("missing Git checkout diagnostic")
	}
	if err := os.WriteFile(filepath.Join(workspace, ".git"), []byte("gitdir: ../fixture"), 0o600); err != nil {
		t.Fatal(err)
	}
	target := appserversupervisor.ReviewTarget{Type: "commit", SHA: strings.Repeat("a", 40)}
	if !reviewWorkspaceAvailable(filepath.Join(workspace, "nested"), &target) {
		t.Fatal("linked worktree marker was not detected")
	}
}

func TestBridgeDoesNotEmitMissingReviewAsSuccess(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv("AGENTS_CODEX_FIXTURE_REVIEW", `{"type":"uncommittedChanges"}`)
	t.Setenv("AGENTS_CODEX_NO_REVIEW_RESULT", "true")
	request := map[string]any{
		"v": 1, "op": "start", "prompt": "Review", "read_only": true,
		"state_dir": state, "reasoning": "low",
		"review": map[string]string{"type": "uncommittedChanges"},
	}
	messages := scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(request)
	}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "thread", "done")
	if !strings.Contains(messages[1].Text, "review") {
		t.Fatalf("missing review diagnostic: %+v", messages[1])
	}
}
