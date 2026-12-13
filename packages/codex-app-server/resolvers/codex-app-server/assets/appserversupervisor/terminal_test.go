package appserversupervisor

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestTerminalOutputIsPlainBoundedText(t *testing.T) {
	var text strings.Builder
	input := strings.Repeat("z", maxTransientToolBytes-1) + "🙂\r\n\x1b\x00\u202e"
	emitTerminal(func(fragment string) {
		if len(fragment) > maxTransientToolBytes || !utf8.ValidString(fragment) {
			t.Fatal("invalid terminal frame")
		}
		text.WriteString(fragment)
	}, input)
	if text.String() != strings.Repeat("z", maxTransientToolBytes-1)+"🙂\n���" {
		t.Fatal("terminal formatting controls were not handled safely")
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
