package main

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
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
	fixtureNativeThreadCursor    = "native!cursor+/~"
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
			if messages[2].NextCursor != fixtureNativeThreadCursor {
				t.Fatal("first thread list page did not preserve the native cursor")
			}
			request.Cursor = inspectionCursorJSON(t, messages[2].NextCursor)
			final := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, final, "success", "option", "done")
			if final[0].ID != "fixture-last" || final[1].NextCursor != "" {
				t.Fatalf("final native list page was incorrect: %+v", final)
			}
			assertThreadInspectionProjection(t, final[:1])
		})
	}
	t.Run("repeated native cursor", func(t *testing.T) {
		t.Setenv(fixtureInspectionMode, "threads-repeated-cursor")
		request := inputMessage{Version: 1, Operation: "inspect", Section: "threads", Cursor: inspectionCursorJSON(t, fixtureNativeThreadCursor)}
		messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
		assertInvalidThreadCursor(t, messages, fixtureNativeThreadCursor)
	})
	if _, err := os.Stat(unusedState); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("thread inspection opened continuation state: %v", err)
	}
}

func TestInspectThreadHistoryPagesAreBoundToScopedHistory(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "thread-history-pages")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "thread_messages", Thread: fixtureThreadID, StateDir: state}
	noControls := func(outputMessage) (*inputMessage, bool) { return nil, false }
	start := scriptedTurn(t, request, noControls)
	assertFixtureHistoryPage(t, start, 72, 135, 1, true)
	cursor := start[len(start)-1].NextCursor
	request.Cursor = inspectionCursorJSON(t, cursor)

	earlier := scriptedTurn(t, request, noControls)
	assertFixtureHistoryPage(t, earlier, 8, 71, 65, true)
	request.Cursor = inspectionCursorJSON(t, earlier[len(earlier)-1].NextCursor)
	final := scriptedTurn(t, request, noControls)
	assertFixtureHistoryPage(t, final, 1, 7, 129, false)
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("history paging opened continuation state: %v", err)
	}

	request.Cursor = inspectionCursorJSON(t, cursor)
	t.Run("changed history", func(t *testing.T) {
		t.Setenv(fixtureInspectionMode, "thread-history-pages-changed")
		messages := scriptedTurn(t, request, noControls)
		assertInvalidThreadCursor(t, messages, cursor)
	})
	t.Run("invalid end index", func(t *testing.T) {
		tampered := rewriteFixtureHistoryCursor(t, cursor, func(data []byte) {
			binary.BigEndian.PutUint32(data[len(data)-4:], 2)
		})
		invalid := request
		invalid.Cursor = inspectionCursorJSON(t, tampered)
		assertInvalidThreadCursor(t, scriptedTurn(t, invalid, noControls), tampered)
	})
	for _, name := range []string{"different workspace", "different thread", "unknown version"} {
		t.Run(name, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "unexpected-launch")
			t.Setenv(fixtureInspectionStartMarker, marker)
			invalid := request
			switch name {
			case "different workspace":
				original, err := os.Getwd()
				if err != nil {
					t.Fatal(err)
				}
				if err := os.Chdir(t.TempDir()); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() {
					if err := os.Chdir(original); err != nil {
						t.Error(err)
					}
				})
			case "different thread":
				invalid.Thread = "other-thread"
			case "unknown version":
				invalid.Cursor = inspectionCursorJSON(t, rewriteFixtureHistoryCursor(t, cursor, func(data []byte) {
					data[0]++
				}))
			}
			assertInvalidThreadCursor(t, scriptedTurn(t, invalid, noControls), cursor)
			if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("malformed or unscoped history cursor started a native read: %v", err)
			}
		})
	}
}

func assertFixtureHistoryPage(t *testing.T, messages []outputMessage, first, last, startPosition int, expectCursor bool) {
	t.Helper()
	count := last - first + 1
	if len(messages) != count+1 {
		t.Fatalf("expected %d messages and a terminal result, got %d events", count, len(messages))
	}
	for index, message := range messages[:count] {
		if message.ID != fmt.Sprintf("assistant-%d", index+startPosition) ||
			message.Text != fmt.Sprintf("Paged history %d", index+first) || message.NextCursor != "" {
			t.Fatalf("message %d has unexpected paging content: %+v", index, message)
		}
	}
	done := messages[count]
	if done.Type != "done" || done.Status != "success" || (done.NextCursor != "") != expectCursor ||
		strings.Contains(done.NextCursor, "Paged history") || strings.Contains(done.NextCursor, fixtureThreadID) {
		t.Fatal("incorrect history page terminal result")
	}
}

func assertInvalidThreadCursor(t *testing.T, messages []outputMessage, cursor string) {
	t.Helper()
	checkEvents(t, messages, "failure", "done")
	if messages[0].NextCursor != "" || strings.Contains(messages[0].Text, cursor) {
		t.Fatal("failed inspection emitted an opaque cursor")
	}
}

func inspectionCursorJSON(t *testing.T, cursor string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(cursor)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func rewriteFixtureHistoryCursor(t *testing.T, cursor string, update func([]byte)) string {
	t.Helper()
	data, err := base64.RawURLEncoding.Strict().DecodeString(cursor)
	if err != nil {
		t.Fatal("expected a canonical binary history cursor")
	}
	update(data)
	return base64.RawURLEncoding.EncodeToString(data)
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
		{mode: "threads-malformed-cursor", section: "threads"},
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
		{Operation: "start", Prompt: "Unexpected start", Cursor: json.RawMessage(`"native"`)},
		{Operation: "inspect", Section: "models", Cursor: json.RawMessage(`"native"`)},
		{Operation: "inspect", Section: "threads", Cursor: json.RawMessage(`""`)},
		{Operation: "inspect", Section: "threads", Cursor: json.RawMessage(`null`)},
		{Operation: "inspect", Section: "threads", Cursor: json.RawMessage(`5`)},
		{Operation: "inspect", Section: "threads", Cursor: inspectionCursorJSON(t, "space separated")},
		{Operation: "inspect", Section: "threads", Cursor: inspectionCursorJSON(t, "é")},
		{Operation: "inspect", Section: "threads", Cursor: inspectionCursorJSON(t, "control\x7f")},
		{Operation: "inspect", Section: "threads", Cursor: inspectionCursorJSON(t, strings.Repeat("x", 2049))},
		{Operation: "inspect", Section: "thread_messages", Thread: fixtureThreadID, Cursor: inspectionCursorJSON(t, "not-a-history-cursor")},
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
			Cursor        *string `json:"cursor"`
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
		if params.Cursor != nil {
			if *params.Cursor != fixtureNativeThreadCursor {
				return nil, errors.New("incorrect native thread list cursor")
			}
			matching["id"] = "fixture-last"
			if mode == "threads-repeated-cursor" {
				return map[string]any{"data": []any{matching}, "nextCursor": fixtureNativeThreadCursor}, nil
			}
			return map[string]any{"data": []any{foreign, matching}, "nextCursor": nil}, nil
		}
		nextCursor := fixtureNativeThreadCursor
		if mode == "threads-malformed-cursor" {
			nextCursor = "invalid native cursor"
		}
		return map[string]any{"data": []any{matching, foreign, preview}, "nextCursor": nextCursor}, nil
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
	if mode == "thread-history-pages" || mode == "thread-history-pages-changed" {
		items := make([]map[string]string, 0, 135)
		for index := 1; index <= 135; index++ {
			text := fmt.Sprintf("Paged history %d", index)
			if mode == "thread-history-pages-changed" && index == 1 {
				text = "Updated older history"
			}
			items = append(items, map[string]string{"type": "agentMessage", "text": text})
		}
		return []any{map[string]any{"items": items}}
	}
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
