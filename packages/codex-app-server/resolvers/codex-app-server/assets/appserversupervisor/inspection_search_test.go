package appserversupervisor

import (
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestInspectionMessageSearchFoldsUnicodeAndPreservesOriginalMatch(t *testing.T) {
	original := "ος Kſ"
	text := strings.Repeat("🙂", 2000) + original + strings.Repeat("界", 2000)
	start, end, matched := findInspectionMatch(text, inspectionSimpleFold("ΟΣ ks"))
	if !matched || text[start:end] != original {
		t.Fatal("simple folding changed or missed the original Unicode match")
	}
	preview := cropInspectionMatch(text, start, end, maxInspectionMessageBytes)
	if len(preview) > maxInspectionMessageBytes || !utf8.ValidString(preview) ||
		!strings.Contains(preview, original) || !strings.HasPrefix(preview, "…") || !strings.HasSuffix(preview, "…") {
		t.Fatal("cropping lost the original match or exceeded the text budget")
	}
	excerpt := inspectionMatchExcerpt(text, start, end)
	want := "…" + strings.Repeat("🙂", 50) + original + strings.Repeat("界", 50) + "…"
	if excerpt != want {
		t.Fatalf("unexpected match excerpt: %q", excerpt)
	}
	if _, _, matched := findInspectionMatch("Straße", inspectionSimpleFold("STRASSE")); matched {
		t.Fatal("simple folding must not expand one rune into two")
	}
	if _, _, matched := findInspectionMatch("just one", inspectionSimpleFold(".*")); matched {
		t.Fatal("search treated a literal query as a pattern")
	}
}

func TestInspectionLatestMatchUsesOnlyValidatedMessageText(t *testing.T) {
	raw := json.RawMessage(`[{"items":[
		{"type":"agentMessage","text":"needle one"},
		{"type":"userMessage","content":[{"type":"image","url":"needle"},{"type":"text","text":"NEEDLE two"}]},
		{"type":"reasoning","text":"needle three"}
	]}]`)
	excerpt, err := latestInspectionMatch(raw, "NEEDLE")
	if err != nil || excerpt != "2 messages · User · NEEDLE two" {
		t.Fatalf("unexpected latest match: %q, %v", excerpt, err)
	}
	for _, invalid := range []json.RawMessage{
		nil,
		json.RawMessage(`null`),
		json.RawMessage(`[{"items":[{"type":"agentMessage","text":"NEEDLE"},{"type":"userMessage","content":[{"type":"text"}]}]}]`),
	} {
		if excerpt, err := latestInspectionMatch(invalid, "NEEDLE"); err == nil || excerpt != "" {
			t.Fatalf("invalid history yielded a result: %q, %v", excerpt, err)
		}
	}
	if excerpt, err := latestInspectionMatch(json.RawMessage(`[]`), "NEEDLE"); err != nil || excerpt != "" {
		t.Fatalf("empty history should have no match: %q, %v", excerpt, err)
	}
}

func TestInspectionMatchCountsMessagesAndKeepsTheWholeQueryVisible(t *testing.T) {
	query := strings.Repeat("k", 256)
	match := strings.Repeat("K", 256)
	text := strings.Repeat("🌱", 80) + match + " " + match
	raw := json.RawMessage(fmt.Sprintf(`[{"items":[{"type":"agentMessage","text":%q}]}]`, text))
	excerpt, err := latestInspectionMatch(raw, inspectionSimpleFold(query))
	if err != nil || !strings.HasPrefix(excerpt, "1 message · Assistant · ") {
		t.Fatalf("unexpected speaker or message count: %q, %v", excerpt, err)
	}
	visible := []rune(excerpt)
	if !strings.Contains(string(visible[:min(len(visible), 360)]), match) {
		t.Fatal("the speaker label displaced the search text from the visible excerpt")
	}
}

func TestInspectionSearchMessagesPaginatesFilteredHistoryAndBindsCursor(t *testing.T) {
	workspace := filepath.Clean(t.TempDir())
	thread := "thread-fixture"
	query := "mAtCh"
	items := make([]map[string]any, 0, 140)
	for index := 0; index < 70; index++ {
		items = append(items, map[string]any{"type": "agentMessage", "text": "unrelated"})
		items = append(items, map[string]any{
			"type": "userMessage",
			"content": []map[string]string{
				{"type": "text", "text": fmt.Sprintf("Match %d", index)},
			},
		})
	}
	raw, err := json.Marshal([]map[string]any{{"items": items}})
	if err != nil {
		t.Fatal(err)
	}

	first, err := projectInspectionThreadMessages(raw, workspace, thread, query, inspectionHistoryCursor{})
	if err != nil || len(first.Options) != 64 || first.Options[0].Text != "Match 6" ||
		first.Options[63].Text != "Match 69" || first.NextCursor == "" {
		t.Fatalf("unexpected first filtered page: %d options, %v", len(first.Options), err)
	}
	cursor, err := decodeInspectionHistoryCursor(first.NextCursor, workspace, thread, query)
	if err != nil {
		t.Fatal(err)
	}
	second, err := projectInspectionThreadMessages(raw, workspace, thread, query, cursor)
	if err != nil || len(second.Options) != 6 || second.Options[0].Text != "Match 0" ||
		second.Options[5].Text != "Match 5" || second.NextCursor != "" {
		t.Fatalf("unexpected last filtered page: %d options, %v", len(second.Options), err)
	}
	for _, otherSearch := range []string{"", "match", "another"} {
		if _, err := decodeInspectionHistoryCursor(first.NextCursor, workspace, thread, otherSearch); !errors.Is(err, ErrInspectionCursor) {
			t.Fatalf("cursor accepted a different search %q: %v", otherSearch, err)
		}
	}
	changed := append(json.RawMessage(" "), raw...)
	if _, err := projectInspectionThreadMessages(changed, workspace, thread, query, cursor); !errors.Is(err, ErrInspectionCursor) {
		t.Fatalf("cursor accepted changed history: %v", err)
	}
}

func TestInspectionSearchRequestRequiresBoundedSingleLineQuery(t *testing.T) {
	for _, section := range []InspectionSection{InspectSearchThreads, InspectSearchArchivedThreads, InspectSearchMessages} {
		thread := ""
		if section == InspectSearchMessages {
			thread = "thread-id"
		}
		valid := InspectionRequest{Section: section, Thread: thread, Search: strings.Repeat("é", 128)}
		if err := valid.Validate(); err != nil {
			t.Fatalf("valid %s request was rejected: %v", section, err)
		}
		for _, query := range []string{"", " ", "a\nb", "a\u2029b", "a\tb", strings.Repeat("é", 129)} {
			request := valid
			request.Search = query
			if err := request.Validate(); err == nil {
				t.Fatalf("%s allowed invalid query %q", section, query)
			}
		}
		request := valid
		if thread == "" {
			request.Thread = "thread-id"
		} else {
			request.Thread = ""
		}
		if err := request.Validate(); err == nil {
			t.Fatalf("%s accepted incorrect thread scope", section)
		}
	}
}

func TestInspectionSearchRejectsOversizedCandidatePageBeforeScopeFiltering(t *testing.T) {
	workspace := t.TempDir()
	foreign := t.TempDir()
	rows := make([]map[string]any, maxInspectionSearchThreads+1)
	for index := range rows {
		rows[index] = map[string]any{
			"id": fmt.Sprintf("outside-%d", index), "cwd": foreign, "updatedAt": 0,
		}
	}
	raw, err := json.Marshal(map[string]any{"data": rows, "nextCursor": "next-fixture"})
	if err != nil {
		t.Fatal(err)
	}
	if page, err := projectInspectionThreads(raw, workspace, maxInspectionSearchThreads); err == nil || page.NextCursor != "" {
		t.Fatal("the search accepted too many native candidates or forwarded the rejected cursor")
	}
	page, err := projectInspectionThreads(raw, workspace, maxInspectionThreads)
	if err != nil || len(page.Options) != 0 || page.NextCursor != "next-fixture" {
		t.Fatalf("legacy listing rejected its valid empty workspace page: %+v, %v", page, err)
	}
}
