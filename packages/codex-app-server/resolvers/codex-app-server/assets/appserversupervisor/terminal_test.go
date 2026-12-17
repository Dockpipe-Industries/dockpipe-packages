package appserversupervisor

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestDeclinedStatusIsLimitedToStableCommandAndPatchCompletion(t *testing.T) {
	for _, kind := range []string{"commandExecution", "fileChange", "mcpToolCall", "agentMessage", "plan"} {
		want := kind == "commandExecution" || kind == "fileChange"
		if validItemCompleted(kind, "declined", true) != want {
			t.Errorf("unexpected stable completion for %s", kind)
		}
		if validItemCompleted(kind, "declined", false) || validItemStarted(kind, "declined") {
			t.Errorf("accepted declined outside stable completion for %s", kind)
		}
	}
}

func TestTerminalOutputIsPlainBoundedText(t *testing.T) {
	var text strings.Builder
	input := strings.Repeat("z", maxTransientToolBytes-1) + "🙂\r\n\x1b\x00\u202e\rnext"
	emitTerminal(func(fragment string) {
		if len(fragment) > maxTransientToolBytes || !utf8.ValidString(fragment) {
			t.Fatal("invalid terminal frame")
		}
		text.WriteString(fragment)
	}, input)
	if text.String() != strings.Repeat("z", maxTransientToolBytes-1)+"🙂\n���\nnext" {
		t.Fatal("terminal formatting controls were not handled safely")
	}
}

func TestTerminalInteractionRequiresMatchingCommand(t *testing.T) {
	const raw = `{"threadId":"t1","turnId":"u1","itemId":"i1","processId":"456","stdin":"private-input"}`
	var output strings.Builder
	s := &Supervisor{
		started: true, initialized: true,
		initialization: InitializationConfig{StableWire: true},
		lifecycle: lifecycleState{
			threadID: "t1", turnID: "u1", active: true, itemID: "i1",
			itemType: "commandExecution", commandProcess: "456",
		},
		terminalSink: func(text string) { output.WriteString(text) },
	}
	for _, field := range []string{"t1", "u1", "i1", "456"} {
		wrong := strings.Replace(raw, field, "other", 1)
		if reason := s.handleNotification(terminalInteraction, []byte(wrong)); reason != DisconnectCorrelationMismatch {
			t.Fatalf("unmatched %s: %s", field, reason)
		}
	}
	for _, invalid := range []string{
		strings.Replace(raw, `"private-input"`, "null", 1),
		strings.Replace(raw, `"private-input"`, `"","stdin":""`, 1),
		strings.Replace(raw, `,"stdin":"private-input"`, "", 1),
		strings.Replace(raw, `"456"`, "null", 1),
	} {
		if reason := s.handleNotification(terminalInteraction, []byte(invalid)); reason == "" {
			t.Fatal("accepted ambiguous terminal interaction")
		}
	}
	s.lifecycle.itemType = "fileChange"
	s.terminalSink = nil
	const delta = `{"threadId":"t1","turnId":"u1","itemId":"i1","delta":"private-output"}`
	if reason := s.handleNotification("item/commandExecution/outputDelta", []byte(delta)); reason != DisconnectUnsupportedEvent {
		t.Fatalf("command output for a file change without capture: %s", reason)
	}
	if reason := s.handleNotification(terminalInteraction, []byte(raw)); reason != DisconnectUnsupportedEvent {
		t.Fatalf("wrong tool: %s", reason)
	}
	s.lifecycle = lifecycleState{threadID: "t1", startPending: true}
	if reason := s.handleNotification(terminalInteraction, []byte(raw)); reason != "" {
		t.Fatalf("early input: %s", reason)
	}
	queued := s.lifecycle.earlyNotifications
	if len(queued) != 1 || bytes.Contains(queued[0].raw, []byte("private-input")) || output.Len() != 0 {
		t.Fatal("input was retained or displayed before confirmation")
	}
}

func TestEarlyImageEchoKeepsCorrelationWithoutContent(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	s.initialization.StableWire = true
	s.lifecycle.startPending = true
	echo := strings.Repeat("a", 700000)
	fields := map[string]any{
		"threadId": "thread-1", "turnId": "turn-1",
		"item": map[string]any{"type": "userMessage", "id": "user-1",
			"content": []map[string]string{{"type": "image", "url": "data:image/png;base64," + echo}}},
	}
	raw, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	for _, method := range []string{"item/started", "item/completed"} {
		if reason := s.handleNotification(method, raw); reason != "" {
			t.Fatalf("rejected %s: %s", method, reason)
		}
	}
	if len(s.lifecycle.earlyNotifications) != 2 || s.lifecycle.earlyNotificationBytes >= 1024 {
		t.Fatal("early queue retained the image or lost a notification")
	}
	for _, frame := range s.lifecycle.earlyNotifications {
		var params eventParams
		if json.Unmarshal(frame.raw, &params) != nil || params.ThreadID != "thread-1" ||
			params.TurnID != "turn-1" || params.Item.ID != "user-1" || params.Item.Type != "userMessage" ||
			bytes.Contains(frame.raw, []byte("content")) {
			t.Fatal("invalid correlation projection")
		}
	}
}
