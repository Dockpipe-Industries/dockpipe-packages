package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestMCPStartupBoundsAndCorrelation(t *testing.T) {
	var labels []string
	s := &Supervisor{
		initialization: InitializationConfig{ToolProgress: true, StableWire: true},
		lifecycle:      lifecycleState{threadID: "local", active: true},
		activitySink: func(update TransientActivity) {
			labels = append(labels, update.Tool)
		},
	}
	notify := func(raw string, want DisconnectReason) {
		t.Helper()
		if got := s.handleNotification(mcpStartupNotification, json.RawMessage(raw)); got != want {
			t.Fatalf("reason = %q, want %q", got, want)
		}
	}
	notify(`{"name":"private","status":"ready"}`, "")
	notify(`{"threadId":null,"name":"private","status":"ready"}`, "")
	notify(`{"threadId":"other","name":"private","status":"failed"}`, "")
	notify(`{"threadId":"local","name":"private","status":"unknown"}`, DisconnectMalformedEnvelope)
	notify(`{"threadId":"local","name":"private","status":"ready","status":"failed"}`, DisconnectMalformedEnvelope)
	notify(`{"threadId":"local","name":"private","status":"ready","failureReason":"reauthenticationRequired"}`, DisconnectMalformedEnvelope)
	if len(labels) != 0 || len(s.mcpStartup.status) != 0 {
		t.Fatal("ignored or rejected notices entered startup progress")
	}
	s.lifecycle.active = false
	for i := 0; i <= maxStartupServers; i++ {
		notify(fmt.Sprintf(`{"threadId":"local","name":"private-%d","status":"ready"}`, i), "")
	}
	if len(labels) != 0 || len(s.mcpStartup.status) != maxStartupServers {
		t.Fatal("early startup snapshots were not bounded")
	}
	s.lifecycle.active = true
	notify(`{"threadId":"local","name":"private-0","status":"cancelled"}`, "")
	if len(labels) != 1 || labels[0] != "MCP startup · 63 ready · 1 cancelled · Partial counts" {
		t.Fatalf("unexpected partial counts: %v", labels)
	}
	for i := 0; i < maxStartupLabels; i++ {
		notify(`{"threadId":"local","name":"private-0","status":"starting"}`, "")
		notify(`{"threadId":"local","name":"private-0","status":"ready"}`, "")
	}
	if len(labels) != maxStartupLabels || !strings.HasSuffix(labels[len(labels)-1], "Further updates omitted") {
		t.Fatal("startup output limit was not visible or enforced")
	}
}
