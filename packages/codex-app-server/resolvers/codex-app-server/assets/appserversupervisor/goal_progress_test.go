package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestGoalProgressRequiresMatchingActiveThreadAndTurn(t *testing.T) {
	var activity []TransientActivity
	s := &Supervisor{
		started: true, initialized: true,
		initialization: InitializationConfig{GoalProgress: true, StableWire: true},
		lifecycle:      lifecycleState{threadID: "thread-1", turnID: "turn-1"},
		activitySink: func(value TransientActivity) {
			activity = append(activity, value)
		},
	}
	const update = `{"threadId":"thread-1","turnId":"turn-1","goal":{"threadId":"thread-1","objective":"private","status":"blocked","tokensUsed":2,"timeUsedSeconds":1,"createdAt":1,"updatedAt":2}}`
	notify := func(raw string, want DisconnectReason) {
		t.Helper()
		if reason := s.handleNotification("thread/goal/updated", json.RawMessage(raw)); reason != want {
			t.Fatalf("got %q, want %q", reason, want)
		}
	}
	notify(update, "")
	s.lifecycle.active = true
	if reason := s.handleNotification("thread/goal/cleared", json.RawMessage(`{"threadId":"thread-1"}`)); reason != "" {
		t.Fatal(reason)
	}
	notify(strings.ReplaceAll(update, "thread-1", "thread-2"), DisconnectCorrelationMismatch)
	notify(strings.Replace(update, "thread-1", "thread-2", 1), DisconnectMalformedEnvelope)
	notify(strings.Replace(update, "turn-1", "turn-2", 1), DisconnectCorrelationMismatch)
	notify(strings.Replace(update, "blocked", "invalid", 1), DisconnectMalformedEnvelope)
	notify(strings.Replace(update, `"turn-1"`, `""`, 1), DisconnectMalformedEnvelope)
	notify(strings.Replace(update, `"tokensUsed":2`, `"tokensUsed":2,"tokensUsed":3`, 1), DisconnectMalformedEnvelope)
	if len(activity) != 0 {
		t.Fatal("an idle or invalid update produced activity")
	}
	notify(strings.Replace(update, `"turn-1"`, "null", 1), "")
	notify(strings.Replace(update, `"turnId":"turn-1",`, "", 1), "")
	s.lifecycle.turnID = "turn-2"
	notify(strings.Replace(update, "turn-1", "turn-2", 1), "")
	if len(activity) != 2 {
		t.Fatalf("got %d status updates across two turns", len(activity))
	}
	for _, item := range activity {
		if item != (TransientActivity{Tool: "Provider goal · Blocked"}) {
			t.Fatal("goal notification exposed more than a fixed label")
		}
	}
}
