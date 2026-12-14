package main

import (
	"bytes"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTerminalOutputIsOptInAndTransient(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		_, state := fakeEnvironment(t)
		messages := scriptedTurn(t, inputMessage{
			Version: 1, Operation: "start", Prompt: "terminal preview", StateDir: state, ReadOnly: true, TerminalOutput: enabled,
		}, func(outputMessage) (*inputMessage, bool) { return nil, false })
		if len(messages) == 0 || messages[len(messages)-1].Status != "success" {
			t.Fatalf("terminal turn did not complete: %+v", messages)
		}
		var text strings.Builder
		var labels []string
		for _, message := range messages {
			if message.Type == "tool" {
				labels = append(labels, message.Text)
			}
			if message.Type == "terminal" {
				text.WriteString(message.Text)
			} else if strings.Contains(message.Text, "private-") {
				t.Fatal("command output entered the transcript")
			}
		}
		const pair = "Command execution · Requested\nCommand execution · Completed"
		if strings.Join(labels, "\n") != pair+"\n"+pair {
			t.Fatalf("unexpected command phases: %v", labels)
		}
		if enabled {
			if strings.Contains(text.String(), "private-stdin") || strings.Contains(text.String(), "12345") ||
				strings.Count(text.String(), "[Waiting for command]") != 1 ||
				strings.Count(text.String(), "[Provider sent input]") != 1 {
				t.Fatalf("unexpected terminal interaction: %q", text.String())
			}
			if strings.Count(text.String(), "private-stream") != 1 || !strings.Contains(text.String(), "private-final") ||
				strings.Contains(text.String(), "\x1b") || strings.Count(text.String(), "exit 0") != 2 {
				t.Fatalf("unexpected terminal content: %q", text.String())
			}
		} else if text.Len() != 0 {
			t.Fatal("received terminal data without requesting it")
		}
		err := filepath.WalkDir(state, func(path string, entry fs.DirEntry, err error) error {
			if err != nil || entry.IsDir() {
				return err
			}
			contents, err := os.ReadFile(path)
			if bytes.Contains(contents, []byte("private-")) {
				t.Fatal("terminal content entered persistent provider state")
			}
			return err
		})
		if err != nil {
			t.Fatal(err)
		}
	}
}

func TestTerminalOutputBudgetPreservesTerminalEvent(t *testing.T) {
	var output bytes.Buffer
	stream := newOutputStream(&output, nil)
	for i := 0; i < 11; i++ {
		stream.terminal(strings.Repeat("🙂", 1950))
	}
	stream.write(terminal("success", ""))
	if !stream.close() {
		t.Fatal("stream stalled")
	}
	events := readBoundedOutput(t, &output)
	var text strings.Builder
	for _, message := range events {
		text.WriteString(message.Text)
	}
	if text.String() != strings.Repeat("🙂", 16384)+"\n[Output truncated]\n" || events[len(events)-1].Status != "success" {
		t.Fatal("terminal preview did not stop at the output limit")
	}
}
