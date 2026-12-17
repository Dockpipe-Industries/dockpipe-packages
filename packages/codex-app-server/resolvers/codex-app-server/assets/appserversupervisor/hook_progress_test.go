package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestHookProgressCorrelation(t *testing.T) {
	var updates []TransientActivity
	s := &Supervisor{
		started: true, initialized: true,
		initialization: InitializationConfig{ToolProgress: true, StableWire: true},
		lifecycle:      lifecycleState{threadID: "thread-1", turnID: "turn-1"},
		activitySink: func(activity TransientActivity) {
			updates = append(updates, activity)
		},
	}
	const raw = `{"threadId":"thread-1","turnId":"turn-1","run":{"eventName":"postToolUse","status":"blocked","executionMode":"async","scope":"turn"}}`
	notify := func(message string, want DisconnectReason) {
		t.Helper()
		if reason := s.handleNotification("hook/completed", json.RawMessage(message)); reason != want {
			t.Fatalf("got %q, expected %q", reason, want)
		}
	}
	notify(raw, "")
	s.lifecycle.active = true
	notify(strings.Replace(raw, `"turn-1"`, "null", 1), "")
	notify(strings.Replace(raw, `"turnId":"turn-1",`, "", 1), "")
	notify(strings.Replace(raw, `"turn"`, `"thread"`, 1), "")
	late := strings.Replace(raw, "turn-1", "turn-0", 1)
	notify(late, "")
	notify(strings.Replace(late, "async", "sync", 1), DisconnectCorrelationMismatch)
	notify(strings.Replace(raw, "thread-1", "thread-2", 1), DisconnectCorrelationMismatch)
	notify(strings.Replace(raw, "postToolUse", "private", 1), DisconnectMalformedEnvelope)
	notify(strings.Replace(raw, "blocked", "running", 1), DisconnectMalformedEnvelope)
	notify(strings.Replace(raw, `"blocked"`, `"blocked","status":"failed"`, 1), DisconnectMalformedEnvelope)
	if len(updates) != 0 {
		t.Fatal("unbound, stale or malformed hook produced activity")
	}
	notify(raw, "")
	if len(updates) != 1 || updates[0] != (TransientActivity{Tool: "Hook · After tool use · Blocked"}) {
		t.Fatal("expected only the matching turn's hook label")
	}
}
