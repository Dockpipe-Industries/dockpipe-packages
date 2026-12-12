package appserversupervisor

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStableNotificationFieldsRetainOnlySafeMetadata(t *testing.T) {
	for _, fixture := range []struct {
		method string
		extra  map[string]any
	}{
		{method: "item/reasoning/textDelta", extra: map[string]any{"delta": "private", "contentIndex": 0}},
		{method: "item/reasoning/summaryTextDelta", extra: map[string]any{"delta": "private", "summaryIndex": 0}},
		{method: "item/mcpToolCall/progress", extra: map[string]any{"message": "private"}},
	} {
		fields := map[string]any{"threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1"}
		for name, value := range fixture.extra {
			fields[name] = value
		}
		raw, err := json.Marshal(fields)
		if err != nil || !notificationShapeAllowed(fixture.method, raw) {
			t.Fatalf("native %s fields were rejected", fixture.method)
		}
	}
}

func TestStableUsageAcceptsNullableContextWindowButRejectsNullCounters(t *testing.T) {
	usage := map[string]any{"cachedInputTokens": 0, "inputTokens": 3, "outputTokens": 2, "reasoningOutputTokens": 1, "totalTokens": 5}
	fields := map[string]any{"last": usage, "total": usage, "modelContextWindow": nil}
	valid, err := json.Marshal(fields)
	if err != nil || !validTokenUsageShape(valid) {
		t.Fatal("nullable context window was rejected")
	}
	usage["inputTokens"] = nil
	invalid, err := json.Marshal(fields)
	if err != nil || validTokenUsageShape(invalid) {
		t.Fatal("null input token counter was accepted")
	}
}

func TestRerouteMetadataIgnoresFreeFormText(t *testing.T) {
	content := map[string]any{"text": "grep for model_rerouted", "arguments": map[string]bool{"modelRerouted": true}}
	raw, err := json.Marshal(content)
	if err != nil || containsModelReroute(raw) {
		t.Fatal("free-form content was mistaken for model metadata")
	}
	content["modelRerouted"] = true
	raw, err = json.Marshal(content)
	if err != nil || !containsModelReroute(raw) {
		t.Fatal("explicit model reroute metadata was missed")
	}
}

func TestNativeFileChangePresentationRequiresBoundedWorkspaceChanges(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	change := providerFileChange{Path: filepath.Join(root, "notes.txt"), Diff: "+new notes"}
	change.Kind.Type = "add"
	roots := map[string]bool{root: true}
	text := presentFileChanges([]providerFileChange{change}, roots)
	if !strings.Contains(text, change.Path) || !strings.Contains(text, change.Diff) {
		t.Fatalf("file review omitted a required detail: %q", text)
	}
	change.Path = filepath.Join(root, "docs", "new", "notes.txt")
	if text := presentFileChanges([]providerFileChange{change}, roots); !strings.Contains(text, change.Path) {
		t.Fatal("review rejected the addition in a nonexistent workspace directory")
	}
	change.Path = filepath.Join(root, "..", "outside.txt")
	if text := presentFileChanges([]providerFileChange{change}, roots); text != "" {
		t.Fatalf("out-of-workspace file was offered for approval: %q", text)
	}
	if err := os.Symlink(filepath.Join(root, "missing"), filepath.Join(root, "broken")); err == nil {
		change.Path = filepath.Join(root, "broken", "notes.txt")
		if text := presentFileChanges([]providerFileChange{change}, roots); text != "" {
			t.Fatal("review accepted a broken symlink")
		}
	}
}

func TestNativeContextCompactionAcceptsEqualCumulativeTokenCounts(t *testing.T) {
	s, child, _, _, _ := startEventTurn(t)
	compaction := map[string]any{
		"threadId": "thread-1", "turnId": "turn-1",
		"item": map[string]string{"type": "contextCompaction", "id": "compaction-1"},
	}
	raw, err := json.Marshal(compaction)
	if err != nil {
		t.Fatal(err)
	}
	for _, phase := range []string{"started", "completed"} {
		sendNotification(t, child, "item/"+phase, string(raw))
		if event := nextEvent(t, s); event.Summary != "item_"+phase || event.Correlation.ActivityID != "compaction-1" {
			t.Fatalf("compaction %s event = %+v", phase, event)
		}
	}
	for _, total := range []int{20, 20, 19} {
		usage := map[string]any{"threadId": "thread-1", "turnId": "turn-1", "tokenUsage": map[string]int{"totalTokens": total}}
		raw, err := json.Marshal(usage)
		if err != nil {
			t.Fatal(err)
		}
		sendNotification(t, child, "thread/tokenUsage/updated", string(raw))
		event := nextEvent(t, s)
		if total == 20 && event.Summary != "token_usage_total_20" {
			t.Fatalf("repeated cumulative usage was rejected: %+v", event)
		}
		if total == 19 && event.Summary != string(DisconnectEventOrdering) {
			t.Fatalf("decreasing cumulative usage was accepted: %+v", event)
		}
	}
}
