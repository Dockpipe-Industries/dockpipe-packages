package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const agentsMaxLine = 256 * 1024

func TestOutputSplitsMaximumAssistantTextByEncodedSize(t *testing.T) {
	const deltaFrameOverhead = len(`{"type":"delta","text":""}`) + 1
	encodedBeforeEmoji := agentsMaxLine - deltaFrameOverhead - 2
	prefix := strings.Repeat("&", encodedBeforeEmoji/6) + strings.Repeat("x", encodedBeforeEmoji%6)
	text := prefix + "🙂<>&\"\\\t\r\n\b\f\x1f\u2028\u2029"
	text += strings.Repeat("&", 256*1024-len(text))

	for _, source := range []string{"live delta", "completed text"} {
		t.Run(source, func(t *testing.T) {
			var output bytes.Buffer
			stream := newOutputStream(&output, nil)
			stream.write(outputMessage{Type: "thread", Thread: "thread-1"})
			switch source {
			case "live delta":
				stream.activity(appserversupervisor.TransientActivity{Delta: text})
				stream.completeText("The fallback must not duplicate a streamed delta.")
			case "completed text":
				stream.completeText(text)
			}
			stream.write(terminal("success", ""))
			if !stream.close() {
				t.Fatal("output did not drain")
			}

			messages := readBoundedOutput(t, &output)
			if len(messages) < 4 || messages[0].Type != "thread" ||
				messages[len(messages)-1].Type != "done" || messages[len(messages)-1].Status != "success" {
				t.Fatalf("split delta did not preserve thread, deltas and terminal order: %d frames", len(messages))
			}
			if messages[1].Text != prefix || !strings.HasPrefix(messages[2].Text, "🙂") {
				t.Fatal("the frame boundary did not preserve the complete emoji")
			}
			var reconstructed strings.Builder
			for _, frame := range messages[1 : len(messages)-1] {
				if frame.Type != "delta" || frame.Text == "" {
					t.Fatal("split produced an unexpected frame")
				}
				reconstructed.WriteString(frame.Text)
			}
			if reconstructed.String() != text {
				t.Fatal("joined deltas did not preserve the entire assistant text")
			}
		})
	}
}

func TestOutputAllowsAnExactlyFullLineIncludingNewline(t *testing.T) {
	var output bytes.Buffer
	stream := newOutputStream(&output, nil)
	text := strings.Repeat("x", agentsMaxLine-len(`{"type":"delta","text":""}`)-1)
	stream.activity(appserversupervisor.TransientActivity{Delta: text})
	if !stream.close() {
		t.Fatal("output did not drain")
	}
	if output.Len() != agentsMaxLine {
		t.Fatalf("encoded frame has %d bytes, want %d including newline", output.Len(), agentsMaxLine)
	}
	messages := readBoundedOutput(t, &output)
	if len(messages) != 1 || messages[0].Text != text {
		t.Fatal("an exactly full line did not round-trip as one frame")
	}
}

func readBoundedOutput(t *testing.T, output *bytes.Buffer) []outputMessage {
	t.Helper()
	var messages []outputMessage
	for output.Len() != 0 {
		frame, err := output.ReadBytes('\n')
		if err != nil || len(frame) > agentsMaxLine || !utf8.Valid(frame) {
			t.Fatalf("invalid JSONL frame of %d bytes: %v", len(frame), err)
		}
		var message outputMessage
		if err := json.Unmarshal(frame, &message); err != nil {
			t.Fatalf("could not decode bounded JSONL: %v", err)
		}
		messages = append(messages, message)
	}
	return messages
}
