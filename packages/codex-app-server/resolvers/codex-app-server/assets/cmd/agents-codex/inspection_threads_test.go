package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"
)

const (
	fixtureInspectionStartMarker = "AGENTS_CODEX_FIXTURE_INSPECTION_STARTED"
	fixtureInspectionExtraRPC    = "AGENTS_CODEX_FIXTURE_INSPECTION_EXTRA_RPC"
	fixtureThreadID              = "fixture-thread-id"
	fixtureThreadTruncation      = "\n[Message truncated]"
)

var fixtureThreadSearch = strings.Repeat("é", 128)

func TestInspectThreadListsAreScopedAndBounded(t *testing.T) {
	_, unusedState := fakeEnvironment(t)
	search, err := json.Marshal(fixtureThreadSearch)
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		section string
		search  json.RawMessage
	}{
		{section: "threads", search: json.RawMessage(`""`)},
		{section: "archived_threads", search: search},
	} {
		t.Run(test.section, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, test.section)
			request := inputMessage{Version: 1, Operation: "inspect", Section: test.section, Search: test.search, StateDir: unusedState}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "success", "option", "option", "done")
			if messages[0].ID != fixtureThreadID || messages[0].Text != "Fixture title\n2025-01-01T00:00:00Z" ||
				messages[1].ID != "fixture-unnamed" || messages[1].Text != "First preview line\n2024-12-31T00:00:00Z" {
				t.Fatalf("unexpected projected thread rows: %+v", messages[:2])
			}
			assertThreadInspectionProjection(t, messages[:2])
		})
	}
	if _, err := os.Stat(unusedState); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("thread inspection opened continuation state: %v", err)
	}
}

func TestInspectThreadHistoryProjectsOnlyRecentMessages(t *testing.T) {
	fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "thread_messages")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "thread_messages", Thread: fixtureThreadID}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if len(messages) != 65 {
		t.Fatalf("expected 64 bounded messages and a terminal result, got %d events", len(messages))
	}
	if messages[64].Type != "done" || messages[64].Status != "success" {
		t.Fatalf("expected a terminal success, got %+v", messages[64])
	}
	for index, message := range messages[:61] {
		if message.ID != fmt.Sprintf("assistant-%d", index+1) || message.Text != fmt.Sprintf("Stored message %d", index+6) {
			t.Fatalf("history was truncated or reordered incorrectly at message %d", index)
		}
	}
	if messages[61].ID != "user-62" || messages[61].Text != "Literal <caption>\nMore text" {
		t.Fatalf("user text projection included additional data: %+v", messages[61])
	}
	longText := strings.Repeat("a", 4096-len(fixtureThreadTruncation)-2) + fixtureThreadTruncation
	if messages[62].ID != "assistant-63" || messages[62].Text != longText {
		t.Fatal("truncation did not preserve the byte budget or UTF-8 boundary")
	}
	if messages[63].ID != "assistant-64" || messages[63].Text != "Visible text"+fixtureThreadTruncation {
		t.Fatal("long leading whitespace hid the visible message")
	}
	assertThreadInspectionProjection(t, messages[:64])
}

func TestInspectThreadRejectsChangedScopesAndMalformedResponses(t *testing.T) {
	fakeEnvironment(t)
	extraRPC := filepath.Join(t.TempDir(), "unexpected-read")
	t.Setenv(fixtureInspectionExtraRPC, extraRPC)
	for _, test := range []struct {
		mode    string
		section string
		thread  string
	}{
		{mode: "thread-scope-outside", section: "thread_messages", thread: fixtureThreadID},
		{mode: "thread-scope-alias", section: "thread_messages", thread: fixtureThreadID},
		{mode: "thread-scope-changed", section: "thread_messages", thread: fixtureThreadID},
		{mode: "thread-cwd-changed", section: "thread_messages", thread: fixtureThreadID},
		{mode: "thread-message-alias", section: "thread_messages", thread: fixtureThreadID},
		{mode: "thread-history-oversized", section: "thread_messages", thread: fixtureThreadID},
		{mode: "threads-malformed", section: "threads"},
	} {
		t.Run(test.mode, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, test.mode)
			request := inputMessage{Version: 1, Operation: "inspect", Section: test.section, Thread: test.thread}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "failure", "done")
			if _, err := os.Stat(extraRPC); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("native inspection went past the allowed scope check: %v", err)
			}
		})
	}
}

func TestInspectRejectsIncompatibleThreadFiltersBeforeNativeLaunch(t *testing.T) {
	fakeEnvironment(t)
	marker := filepath.Join(t.TempDir(), "unexpected-launch")
	t.Setenv(fixtureInspectionStartMarker, marker)
	t.Setenv(fixtureInspectionMode, "forbidden-call")
	oversizedSearch, err := json.Marshal(fixtureThreadSearch + "x")
	if err != nil {
		t.Fatal(err)
	}
	for _, request := range []inputMessage{
		{Operation: "start", Prompt: "Unexpected start", Search: json.RawMessage(`""`)},
		{Operation: "inspect", Section: "models", Search: json.RawMessage(`""`)},
		{Operation: "inspect", Section: "threads", Search: json.RawMessage(`null`)},
		{Operation: "inspect", Section: "threads", Search: oversizedSearch},
		{Operation: "inspect", Section: "archived_threads", Thread: fixtureThreadID},
		{Operation: "inspect", Section: "thread_messages"},
		{Operation: "inspect", Section: "thread_messages", Thread: "../other-thread"},
		{Operation: "inspect", Section: "thread_messages", Thread: fixtureThreadID, Search: json.RawMessage(`""`)},
	} {
		request.Version = 1
		messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
		checkEvents(t, messages, "failure", "done")
		if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("unvalidated request launched the native server: %v", err)
		}
	}
}

func assertThreadInspectionProjection(t *testing.T, messages []outputMessage) {
	t.Helper()
	for _, message := range messages {
		if message.Type != "option" || !utf8.ValidString(message.Text) || len(message.Text) > 4096 ||
			strings.Contains(message.ID, "fixture-private") || strings.Contains(message.Text, "fixture-private") {
			t.Fatalf("invalid inspected option %q", message.ID)
		}
		raw, err := json.Marshal(message)
		if err != nil {
			t.Fatal(err)
		}
		var fields map[string]json.RawMessage
		if json.Unmarshal(raw, &fields) != nil || len(fields) != 3 {
			t.Fatalf("option %q includes extra metadata", message.ID)
		}
	}
}

func fakeInspectionThreadReply(request fakeRequest, mode, privateMarker string) (any, error) {
	workspace, err := os.Getwd()
	if err != nil {
		return nil, err
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return nil, err
	}
	decoder := json.NewDecoder(bytes.NewReader(request.Params))
	decoder.DisallowUnknownFields()
	if request.Method == "thread/list" {
		var params struct {
			Cwd           string  `json:"cwd"`
			Limit         int     `json:"limit"`
			StateOnly     bool    `json:"useStateDbOnly"`
			SortKey       string  `json:"sortKey"`
			SortDirection string  `json:"sortDirection"`
			Archived      *bool   `json:"archived"`
			Search        *string `json:"searchTerm"`
		}
		archived := mode == "archived_threads"
		if decoder.Decode(&params) != nil || params.Cwd != workspace || params.Limit != 32 || !params.StateOnly ||
			params.SortKey != "updated_at" || params.SortDirection != "desc" || params.Archived == nil || *params.Archived != archived {
			return nil, errors.New("incorrect native thread list constraints")
		}
		if (archived && (params.Search == nil || *params.Search != fixtureThreadSearch)) || (!archived && params.Search != nil) {
			return nil, errors.New("incorrect native thread search")
		}
		matching := map[string]any{
			"id": fixtureThreadID, "cwd": workspace, "updatedAt": 1735689600,
			"name": " Fixture title\n" + privateMarker, "preview": privateMarker, "path": privateMarker,
		}
		if mode == "threads-malformed" {
			matching["Cwd"] = workspace
		}
		foreign := map[string]any{
			"id": "outside-thread", "cwd": filepath.Join(workspace, "other"), "updatedAt": 1735660000,
			"name": privateMarker,
		}
		preview := map[string]any{
			"id": "fixture-unnamed", "cwd": workspace, "updatedAt": 1735603200,
			"name": nil, "preview": "First preview line\r\n" + privateMarker,
		}
		return map[string]any{"data": []any{matching, foreign, preview}, "nextCursor": privateMarker}, nil
	}

	var params struct {
		ThreadID     string `json:"threadId"`
		IncludeTurns *bool  `json:"includeTurns"`
	}
	if decoder.Decode(&params) != nil || params.ThreadID != fixtureThreadID || params.IncludeTurns == nil {
		return nil, errors.New("incorrect native thread read parameters")
	}
	// A fresh inspection uses initialize as request 1 and metadata read as
	// request 2. The richer history request must come only after that read.
	if (request.ID == 2 && *params.IncludeTurns) || (request.ID == 3 && !*params.IncludeTurns) ||
		(request.ID != 2 && request.ID != 3) {
		return nil, errors.New("history read did not follow a scoped metadata read")
	}
	thread := map[string]any{"id": fixtureThreadID, "cwd": workspace, "turns": []any{}, "path": privateMarker}
	if mode == "thread-scope-outside" {
		thread["cwd"] = filepath.Join(workspace, "other")
	}
	if mode == "thread-scope-alias" {
		thread["Cwd"] = workspace
		thread["cwd"] = filepath.Join(workspace, "other")
	}
	if *params.IncludeTurns {
		if mode == "thread-scope-changed" {
			thread["id"] = "other-thread"
		}
		if mode == "thread-cwd-changed" {
			thread["cwd"] = filepath.Join(workspace, "other")
		}
		thread["turns"] = fakeInspectionHistory(mode, privateMarker)
	}
	return map[string]any{"thread": thread}, nil
}

func fakeInspectionHistory(mode, privateMarker string) []any {
	var old []any
	for index := 1; index <= 66; index++ {
		old = append(old, map[string]string{"type": "agentMessage", "id": privateMarker, "text": fmt.Sprintf("Stored message %d", index)})
	}
	lastText := strings.Repeat("a", 4096-len(fixtureThreadTruncation)-2) + "🙂" + strings.Repeat("b", 32)
	if mode == "thread-history-oversized" {
		lastText = strings.Repeat("x", 1<<20)
	}
	user := map[string]any{
		"type": "userMessage", "id": privateMarker, "content": []map[string]string{
			{"type": "text", "text": "Literal <caption>"},
			{"type": "image", "url": privateMarker},
			{"type": "localImage", "path": privateMarker},
			{"type": "text", "text": "More text"},
		},
	}
	if mode == "thread-message-alias" {
		user["Type"] = "agentMessage"
	}
	items := []any{
		map[string]string{"type": "reasoning", "text": privateMarker},
		map[string]string{"type": "commandExecution", "aggregatedOutput": privateMarker},
		user,
		map[string]string{"type": "agentMessage", "text": " \n "},
		map[string]string{"type": "agentMessage", "text": lastText},
		map[string]string{"type": "agentMessage", "text": strings.Repeat(" ", 5000) + "Visible text"},
	}
	return []any{map[string]any{"items": old}, map[string]any{"items": items}}
}
