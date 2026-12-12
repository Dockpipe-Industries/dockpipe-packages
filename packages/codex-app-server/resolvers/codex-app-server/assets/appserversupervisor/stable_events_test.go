package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func TestStableNativeProgressPublishesOnlyCorrelatedMetadata(t *testing.T) {
	activity := make(chan TransientActivity, 8)
	s, child, scanner := initializedStableLifecycleWithActivity(t, func(value TransientActivity) {
		activity <- value
	})
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	started := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "fixture-input")
		started <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-started; err != nil {
		t.Fatal(err)
	}
	if event := nextEvent(t, s); event.Summary != "turn_started" {
		t.Fatalf("start event = %+v", event)
	}

	for _, fixture := range []struct {
		method   string
		itemType string
		extra    map[string]any
	}{
		{"item/reasoning/textDelta", "reasoning", map[string]any{"delta": "private", "contentIndex": 0}},
		{"item/reasoning/summaryTextDelta", "reasoning", map[string]any{"delta": "private", "summaryIndex": 0}},
		{"item/mcpToolCall/progress", "mcpToolCall", map[string]any{"message": "private"}},
	} {
		item := map[string]string{"id": "item-1", "type": fixture.itemType, "status": "inProgress"}
		params := map[string]any{"threadId": "thread-1", "turnId": "turn-1", "item": item}
		sendStableFixture(t, child, "item/started", params)
		if event := nextEvent(t, s); event.Summary != "item_started" {
			t.Fatalf("item start = %+v", event)
		}

		fields := map[string]any{"threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1"}
		for name, value := range fixture.extra {
			fields[name] = value
		}
		sendStableFixture(t, child, fixture.method, fields)
		event := nextEvent(t, s)
		if event.Kind != providersession.EventProgress || event.Summary != "item_progress" ||
			event.Correlation.SessionID != "thread-1" || event.Correlation.InteractionID != "turn-1" ||
			event.Correlation.ActivityID != "item-1" {
			t.Fatalf("%s projected unexpected progress: %+v", fixture.method, event)
		}
		item["status"] = "completed"
		sendStableFixture(t, child, "item/completed", params)
		if event := nextEvent(t, s); event.Summary != "item_completed" {
			t.Fatalf("item completion = %+v", event)
		}
	}

	select {
	case value := <-activity:
		if value.Tool != "MCP tool call" || value.Delta != "" || value.InputTokens != nil || value.OutputTokens != nil {
			t.Fatalf("unexpected activity = %+v", value)
		}
	default:
		t.Fatal("the fixture omitted the expected safe tool label")
	}
	select {
	case value := <-activity:
		t.Fatalf("native progress leaked into transient content: %+v", value)
	default:
	}
}

func sendStableFixture(t *testing.T, child *fakeChild, method string, fields map[string]any) {
	t.Helper()
	raw, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	sendNotification(t, child, method, string(raw))
}

func TestStablePlanDeltaBeforeTurnAcknowledgementPublishesInOrder(t *testing.T) {
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	started := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "fixture-input")
		started <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	sendStableFixture(t, child, "item/started", map[string]any{
		"threadId": "thread-1", "turnId": "turn-1",
		"item": map[string]string{"id": "plan-1", "type": "plan", "status": "inProgress"},
	})
	sendStableFixture(t, child, "item/plan/delta", map[string]any{
		"threadId": "thread-1", "turnId": "turn-1", "itemId": "plan-1", "delta": "private plan detail",
	})
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-started; err != nil {
		t.Fatal(err)
	}
	for _, expected := range []string{"turn_started", "item_started", "item_progress"} {
		if event := nextEvent(t, s); event.Summary != expected {
			t.Fatalf("early plan event = %+v, want %q", event, expected)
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

func TestStableTerminalCanArriveBeforeFirstItem(t *testing.T) {
	for _, status := range []string{"failed", "interrupted"} {
		t.Run(status, func(t *testing.T) {
			s, child, scanner := initializedStableLifecycle(t)
			policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
			thread := startStableFixtureThread(t, s, child, scanner, policy)
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			result := make(chan error, 1)
			go func() {
				_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
				result <- err
			}()
			_ = lifecycleRequest(t, scanner, "turn/start", 3)
			terminal, err := json.Marshal(map[string]any{
				"threadId": thread.Session.SessionID,
				"turn":     map[string]string{"id": "turn-1", "status": status},
			})
			if err != nil {
				t.Fatal(err)
			}
			sendNotification(t, child, "turn/completed", string(terminal))
			_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
			if err := <-result; err != nil {
				t.Fatal(err)
			}
			if event := nextEvent(t, s); event.State != providersession.StateRunning {
				t.Fatalf("start = %+v", event)
			}
			if event := nextEvent(t, s); event.Summary != "turn_"+status || event.Correlation.InteractionID != "turn-1" {
				t.Fatalf("early terminal = %+v", event)
			}
		})
	}
}

func TestEarlyEventPublicationUsesTurnStartContext(t *testing.T) {
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	// Leave one ordinary slot for turn_started and one reserved terminal slot.
	for len(s.events) < cap(s.events)-2 {
		s.events <- providersession.Event{}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := make(chan error, 1)
	go func() {
		turn, err := s.StartTurn(ctx, thread, policy, "turn-input-1")
		if turn != (LifecycleReference{}) {
			err = errors.New("undelivered early progress returned a turn reference")
		}
		result <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	sendNotification(t, child, "item/started", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"item-1","type":"agentMessage","status":"inProgress"}}`)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))

	deadline := time.After(500 * time.Millisecond)
	for {
		s.mu.RLock()
		reachedPublication := s.lifecycle.itemID == "item-1"
		s.mu.RUnlock()
		if reachedPublication {
			break
		}
		select {
		case <-deadline:
			t.Fatal("the buffered event did not reach publication")
		case <-time.After(time.Millisecond):
		}
	}
	cancel()
	select {
	case err := <-result:
		if err == nil || strings.Contains(err.Error(), "turn reference") {
			t.Fatalf("early publication = %v", err)
		}
	case <-time.After(250 * time.Millisecond):
		t.Fatal("early event delivery ignored the turn start context")
	}
}

func TestStableGoalClearedIsCorrelatedWithoutAdvancingLifecycle(t *testing.T) {
	s, child, scanner := initializedStableLifecycleWithActivity(t, nil)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	for _, fixture := range []struct {
		payload string
		want    DisconnectReason
	}{
		{`{"threadId":"thread-1"}`, ""},
		{`{"threadId":"other"}`, DisconnectCorrelationMismatch},
		{`{"threadId":"thread-1","goal":"unknown"}`, DisconnectMalformedEnvelope},
		{`{"threadId":"other","threadId":"thread-1"}`, DisconnectMalformedEnvelope},
		{`{"threadId":null}`, DisconnectMalformedEnvelope},
		{`{}`, DisconnectMalformedEnvelope},
	} {
		if reason := s.handleNotification("thread/goal/cleared", json.RawMessage(fixture.payload)); reason != fixture.want {
			t.Fatalf("goal notification %s yielded %q, want %q", fixture.payload, reason, fixture.want)
		}
	}
	if current := s.lifecycleReference(""); current != thread {
		t.Fatal("a goal notification changed the active thread")
	}
	select {
	case event := <-s.Events():
		t.Fatalf("goal notification published an unexpected event: %+v", event)
	default:
	}
}
