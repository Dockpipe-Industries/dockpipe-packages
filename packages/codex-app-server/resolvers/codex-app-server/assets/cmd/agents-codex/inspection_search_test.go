package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"
)

const (
	contentSearchQuery = "ΟΣ"
	contentSearchFirst = "content-search-first"
	contentSearchOther = "content-search-other"
	contentSearchToken = "native-search!cursor+/~"
)

func contentSearchJSON(t *testing.T, value string) json.RawMessage {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestInspectContentSearchListsReadScopedCandidatesBeforeProjection(t *testing.T) {
	_, state := fakeEnvironment(t)
	for _, section := range []string{"search_threads", "search_archived_threads"} {
		t.Run(section, func(t *testing.T) {
			mode := "content-search-current"
			if section == "search_archived_threads" {
				mode = "content-search-archived"
			}
			t.Setenv(fixtureInspectionMode, mode)
			request := inputMessage{Version: 1, Operation: "inspect", Section: section, Search: contentSearchJSON(t, contentSearchQuery), StateDir: state}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "success", "option", "done")
			row := messages[0]
			if row.ID != contentSearchFirst || !strings.HasPrefix(row.Text, "Content title\n2025-01-01T00:00:00Z\n") {
				t.Fatalf("search lost title or update metadata: %+v", row)
			}
			if !strings.Contains(row.Text, "\n2 messages · Assistant · ") {
				t.Fatalf("missing count or latest speaker: %q", row.Text)
			}
			if !strings.Contains(row.Text, "Newest ος context") || strings.Contains(row.Text, "Old match") {
				t.Fatal("search did not select the newest Unicode-folded match before truncation")
			}
			if strings.Contains(row.Text, "fixture-private") || !utf8.ValidString(row.Text) || len(row.Text) > 4096 {
				t.Fatal("search projection leaked metadata or exceeded its UTF-8 budget")
			}
			assertThreadInspectionProjection(t, messages[:1])
			if messages[1].NextCursor != contentSearchToken {
				t.Fatal("content search discarded the native continuation cursor")
			}
		})
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("content search opened continuation state: %v", err)
	}
}

func TestInspectContentSearchKeepsCursorOnEmptyMatchPage(t *testing.T) {
	_, _ = fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "content-search-empty")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "search_threads", Search: contentSearchJSON(t, contentSearchQuery)}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "done")
	if messages[0].NextCursor != contentSearchToken {
		t.Fatal("an empty match page hid later native candidates")
	}
	request.Cursor = contentSearchJSON(t, messages[0].NextCursor)
	final := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, final, "success", "done")
	if final[0].NextCursor != "" {
		t.Fatal("final candidate page retained a cursor")
	}
}

func TestInspectContentSearchCandidateFailureStopsWholePage(t *testing.T) {
	_, _ = fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "content-search-invalid-scope")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "search_threads", Search: contentSearchJSON(t, contentSearchQuery)}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "done")
}

func TestInspectMatchingMessagesPageBeforeTruncationAndBindExactQuery(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "content-search-messages")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "search_messages", Thread: contentSearchFirst, Search: contentSearchJSON(t, contentSearchQuery), StateDir: state}
	noControls := func(outputMessage) (*inputMessage, bool) { return nil, false }
	messages := scriptedTurn(t, request, noControls)
	if len(messages) != 65 || messages[64].Status != "success" || messages[64].NextCursor == "" {
		t.Fatalf("matching-message page did not retain 64 rows and a cursor: %d messages", len(messages))
	}
	if messages[0].Text != "Matched ος message 07" || !strings.Contains(messages[63].Text, "ος") || !strings.HasPrefix(messages[63].Text, "…") {
		t.Fatal("matching messages were not selected before truncation and ordered chronologically")
	}
	assertThreadInspectionProjection(t, messages[:64])
	for _, message := range messages[:64] {
		if !strings.HasPrefix(message.ID, "assistant-") || len(message.Text) > 4096 || !utf8.ValidString(message.Text) {
			t.Fatal("matching-message projection escaped its role or text limits")
		}
	}
	cursor := messages[64].NextCursor
	request.Cursor = contentSearchJSON(t, cursor)
	earlier := scriptedTurn(t, request, noControls)
	if len(earlier) != 7 || earlier[0].Text != "Matched ος message 01" || earlier[5].Text != "Matched ος message 06" || earlier[6].NextCursor != "" || earlier[6].Status != "success" {
		t.Fatal("older matching-message continuation was incorrect")
	}
	// Semantically equivalent case folding still changes the exact query bytes.
	request.Search = contentSearchJSON(t, "ος")
	changed := scriptedTurn(t, request, noControls)
	assertInvalidThreadCursor(t, changed, cursor)
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("matching-message search opened continuation state: %v", err)
	}
}

func TestInspectContentSearchRejectsInvalidQueriesBeforeLaunch(t *testing.T) {
	_, _ = fakeEnvironment(t)
	marker := filepath.Join(t.TempDir(), "launched")
	t.Setenv(fixtureInspectionStartMarker, marker)
	t.Setenv(fixtureInspectionMode, "content-search-forbidden")
	for _, section := range []string{"search_threads", "search_archived_threads", "search_messages"} {
		for _, query := range []string{"", "  ", "line\nline", "direction\u200emark", strings.Repeat("é", 129)} {
			request := inputMessage{Version: 1, Operation: "inspect", Section: section, Search: contentSearchJSON(t, query)}
			if section == "search_messages" {
				request.Thread = contentSearchFirst
			}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "failure", "done")
		}
	}
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("invalid content query launched the native provider")
	}
}

func runFakeContentSearch(mode string) error {
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	request := fakeRequest{}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialize" {
		return errors.New("content search expected initialize")
	}
	identity := map[string]string{"userAgent": "codex/0.144.1", "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"}
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: identity}); err != nil {
		return err
	}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialized" {
		return errors.New("content search expected initialized")
	}
	workspace, err := os.Getwd()
	if err != nil {
		return err
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return err
	}
	if mode == "content-search-messages" {
		if err := contentSearchReadPair(decoder, encoder, workspace, contentSearchFirst, mode); err != nil {
			return err
		}
		return contentSearchEOF(decoder)
	}
	request = fakeRequest{}
	if err := decoder.Decode(&request); err != nil || request.Method != "thread/list" {
		return errors.New("content search expected candidate list")
	}
	var params struct {
		Cwd           string  `json:"cwd"`
		Limit         int     `json:"limit"`
		StateOnly     bool    `json:"useStateDbOnly"`
		SortKey       string  `json:"sortKey"`
		SortDirection string  `json:"sortDirection"`
		Archived      *bool   `json:"archived"`
		Cursor        *string `json:"cursor"`
	}
	paramDecoder := json.NewDecoder(strings.NewReader(string(request.Params)))
	paramDecoder.DisallowUnknownFields()
	if paramDecoder.Decode(&params) != nil || params.Cwd != workspace || params.Limit != 8 || !params.StateOnly || params.SortKey != "updated_at" || params.SortDirection != "desc" || params.Archived == nil || *params.Archived != (mode == "content-search-archived") {
		return errors.New("content search candidate request violated workspace, page, archive or title-filter bounds")
	}
	if params.Cursor != nil {
		if *params.Cursor != contentSearchToken {
			return errors.New("content search native cursor changed")
		}
		if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: map[string]any{"data": []any{}, "nextCursor": nil}}); err != nil {
			return err
		}
		return contentSearchEOF(decoder)
	}
	candidates := []any{
		map[string]any{"id": contentSearchFirst, "cwd": workspace, "name": "Content title", "updatedAt": 1735689600},
		map[string]any{"id": "foreign-thread", "cwd": filepath.Join(workspace, "foreign"), "name": "fixture-private", "updatedAt": 1735689500},
		map[string]any{"id": contentSearchOther, "cwd": workspace, "name": "No matching content", "updatedAt": 1735689400},
	}
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: map[string]any{"data": candidates, "nextCursor": contentSearchToken}}); err != nil {
		return err
	}
	for _, id := range []string{contentSearchFirst, contentSearchOther} {
		if err := contentSearchReadPair(decoder, encoder, workspace, id, mode); err != nil {
			return err
		}
		if mode == "content-search-invalid-scope" && id == contentSearchOther {
			return nil
		}
	}
	return contentSearchEOF(decoder)
}

func contentSearchReadPair(decoder *json.Decoder, encoder *json.Encoder, workspace, id, mode string) error {
	for _, history := range []bool{false, true} {
		request := fakeRequest{}
		if err := decoder.Decode(&request); err != nil || request.Method != "thread/read" {
			return errors.New("content search missed scoped read pair")
		}
		var params struct {
			ThreadID     string `json:"threadId"`
			IncludeTurns *bool  `json:"includeTurns"`
		}
		paramDecoder := json.NewDecoder(strings.NewReader(string(request.Params)))
		paramDecoder.DisallowUnknownFields()
		if paramDecoder.Decode(&params) != nil || params.ThreadID != id || params.IncludeTurns == nil || *params.IncludeTurns != history {
			return errors.New("content search dispatched history before scope confirmation")
		}
		thread := map[string]any{"id": id, "cwd": workspace, "turns": []any{}, "path": "fixture-private"}
		if mode == "content-search-invalid-scope" && id == contentSearchOther {
			thread["cwd"] = filepath.Join(workspace, "foreign")
		} else if history {
			thread["turns"] = contentSearchHistory(id, mode)
		}
		if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: map[string]any{"thread": thread}}); err != nil {
			return err
		}
		if mode == "content-search-invalid-scope" && id == contentSearchOther {
			return contentSearchEOF(decoder)
		}
	}
	return nil
}

func contentSearchHistory(id, mode string) []any {
	items := []any{map[string]any{"type": "reasoning", "text": "fixture-private ος"}}
	if mode == "content-search-messages" {
		for index := 1; index <= 70; index++ {
			text := fmt.Sprintf("Matched ος message %02d", index)
			if index == 70 {
				text = "Message 70 " + strings.Repeat("x", 6000) + " ος"
			}
			items = append(items, map[string]any{"type": "agentMessage", "text": text})
		}
	} else if id == contentSearchFirst && mode != "content-search-empty" {
		items = append(items,
			map[string]any{"type": "agentMessage", "text": "Old match ος"},
			map[string]any{"type": "agentMessage", "text": strings.Repeat("x", 6000) + " Newest ος context"},
		)
	} else {
		items = append(items, map[string]any{"type": "agentMessage", "text": "Ordinary unmatched reply"})
	}
	return []any{map[string]any{"items": items}}
}

func contentSearchEOF(decoder *json.Decoder) error {
	request := fakeRequest{}
	if err := decoder.Decode(&request); !errors.Is(err, io.EOF) {
		return errors.New("content search dispatched an extra or unscoped request")
	}
	return nil
}
