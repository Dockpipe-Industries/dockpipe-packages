package appserversupervisor

import (
	"context"
	"encoding/json"
	"testing"
)

func startReviewOrderingFixture(t *testing.T) *Supervisor {
	t.Helper()
	s, child, scanner := initializedStableLifecycleWithActivity(t, func(TransientActivity) {})
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	started := make(chan error, 1)
	go func() {
		input := turnStartInput{
			items:        promptImageItems("fixture", InlineImages{}),
			outputSchema: json.RawMessage(`{"type":"object","additionalProperties":false}`),
		}
		_, err := s.startTurn(context.Background(), thread, policy, input, nil)
		started <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-started; err != nil {
		t.Fatal(err)
	}

	_ = nextEvent(t, s)

	return s
}

const (
	reasoningStart = `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"r","type":"reasoning","status":"inProgress"}}`
	responseStart  = `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"a","type":"agentMessage","status":"inProgress"}}`
	reasoningEnd   = `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"r","type":"reasoning","status":"completed"}}`
	responseEnd    = `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"a","type":"agentMessage","status":"completed","text":"answer"}}`
	reviewEnd      = `{"threadId":"thread-1","turn":{"id":"turn-1","status":"completed"}}`
)

func expectReviewEvent(t *testing.T, s *Supervisor, method, raw, item string) {
	t.Helper()
	if reason := s.handleNotification(method, json.RawMessage(raw)); reason != "" {
		t.Fatalf("%s: %s", method, reason)
	}

	event := nextEvent(t, s)
	if event.Correlation.ActivityID != item {
		t.Fatalf("%s: wrong item %q", method, event.Correlation.ActivityID)
	}
}

func TestStructuredReviewOverlap(t *testing.T) {
	s := startReviewOrderingFixture(t)
	expectReviewEvent(t, s, "item/started", reasoningStart, "r")
	expectReviewEvent(t, s, "item/started", responseStart, "a")
	expectReviewEvent(t, s, "item/completed", reasoningEnd, "r")
	expectReviewEvent(t, s, "item/completed", responseEnd, "a")
	expectReviewEvent(t, s, "turn/completed", reviewEnd, "")
}

func TestStructuredReviewLateReasoning(t *testing.T) {
	s := startReviewOrderingFixture(t)
	expectReviewEvent(t, s, "item/started", reasoningStart, "r")
	expectReviewEvent(t, s, "item/started", responseStart, "a")
	expectReviewEvent(t, s, "item/completed", responseEnd, "a")
	expectReviewEvent(t, s, "item/reasoning/textDelta", `{"threadId":"thread-1","turnId":"turn-1","itemId":"r","delta":"private","contentIndex":0}`, "r")
	expectReviewEvent(t, s, "item/completed", reasoningEnd, "r")
	expectReviewEvent(t, s, "turn/completed", reviewEnd, "")
}

func TestStructuredReviewRejectsInvalidOverlap(t *testing.T) {
	for _, test := range []struct {
		name, method, params string
		want                 DisconnectReason
	}{
		{"unfinished", "turn/completed", reviewEnd, DisconnectEventOrdering},
		{"duplicate", "item/started", responseStart, DisconnectEventOrdering},
		{"wrong turn", "item/completed", `{"threadId":"thread-1","turnId":"turn-2","item":{"id":"r","type":"reasoning","status":"completed"}}`, DisconnectCorrelationMismatch},
		{"wrong type", "item/completed", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"r","type":"agentMessage","status":"completed","text":"private"}}`, DisconnectUnsupportedLifecycle},
		{"wrong delta", "item/agentMessage/delta", `{"threadId":"thread-1","turnId":"turn-1","itemId":"r","delta":"private"}`, DisconnectUnsupportedEvent},
	} {
		t.Run(test.name, func(t *testing.T) {
			s := startReviewOrderingFixture(t)
			expectReviewEvent(t, s, "item/started", reasoningStart, "r")
			expectReviewEvent(t, s, "item/started", responseStart, "a")
			expectReviewEvent(t, s, "item/completed", responseEnd, "a")
			if got := s.handleNotification(test.method, json.RawMessage(test.params)); got != test.want {
				t.Fatalf("got %s, want %s", got, test.want)
			}

			if test.name == "duplicate" && s.OrderingContext() != "item_start/item_agent active=none+reasoning" {
				t.Fatal("expected bounded category-only diagnostic")
			}
		})
	}
}

func TestStructuredReviewRejectsUnrelatedStarts(t *testing.T) {
	for _, test := range []struct {
		name, start string
	}{
		{"same ID", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"r","type":"agentMessage","status":"inProgress"}}`},
		{"second reasoning", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"other","type":"reasoning","status":"inProgress"}}`},
		{"tool", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"other","type":"commandExecution","status":"inProgress"}}`},
	} {
		t.Run(test.name, func(t *testing.T) {
			s := startReviewOrderingFixture(t)
			expectReviewEvent(t, s, "item/started", reasoningStart, "r")
			if reason := s.handleNotification("item/started", json.RawMessage(test.start)); reason != DisconnectEventOrdering {
				t.Fatalf("unexpected result: %s", reason)
			}
		})
	}
}

func TestStructuredReviewLeavesOrdinaryTurnStrict(t *testing.T) {
	s, _, _ := startStableUserInputTurn(t)
	expectReviewEvent(t, s, "item/started", reasoningStart, "r")
	if reason := s.handleNotification("item/started", json.RawMessage(responseStart)); reason != DisconnectEventOrdering {
		t.Fatalf("unexpected result: %s", reason)
	}
}
