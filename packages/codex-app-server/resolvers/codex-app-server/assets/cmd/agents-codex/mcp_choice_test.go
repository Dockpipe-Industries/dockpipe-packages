package main

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func sendFakeMCPChoice(encoder *json.Encoder, threadID, turnID string, id uint64, prompt string) error {
	server := "local-tools"
	if prompt == "MCP other server" {
		server = "other"
	}
	if prompt == "MCP other turn" {
		turnID = "other-turn"
	}
	params := map[string]any{
		"threadId": threadID, "turnId": turnID, "serverName": server,
		"mode": "form", "message": "Pick a format.",
		"requestedSchema": map[string]any{
			"type": "object", "required": []string{"format"},
			"properties": map[string]any{
				"format": map[string]any{"type": "string", "enum": []string{"plain", "cancel"}},
			},
		},
	}
	return encoder.Encode(fakeEnvelope{ID: &id, Method: "mcpServer/elicitation/request", Params: params})
}

func verifyFakeMCPChoice(prompt string, id uint64, raw json.RawMessage) error {
	expected := map[string]string{
		"MCP decline": `{"action":"decline"}`,
		"MCP cancel":  `{"action":"cancel"}`,
		"MCP accept":  `{"action":"accept","content":{"format":"cancel"}}`,
	}
	if id != 83 || expected[prompt] == "" || string(raw) != expected[prompt] {
		return errors.New("unexpected MCP response")
	}
	return nil
}

func TestMCPChoiceBindsExplicitAnswerToServerAndTool(t *testing.T) {
	for prompt, choice := range map[string]int{"MCP decline": 0, "MCP cancel": 1, "MCP accept": 3} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				if !strings.Contains(message.Text, "MCP server local-tools · Tool format · Field format.") ||
					!strings.Contains(message.Text, "Pick a format.") || message.Options == nil || len(*message.Options) != 4 {
					t.Fatalf("unexpected question %+v", message)
				}
				options := *message.Options
				for i, label := range []string{"Decline request", "Cancel request", "Send value: plain", "Send value: cancel"} {
					if options[i].Label != label {
						t.Fatalf("ambiguous option %q", options[i].Label)
					}
				}
				selected := options[choice].ID
				answer := inputMessage{Operation: "answer", ID: message.ID, Choice: &selected}
				stale := answer
				stale.ID = "other-question"
				return []inputMessage{stale, answer, answer}, false
			})
			checkEvents(t, messages, "success", "thread", "tool", "question", "answer_received", "tool", "done")
			if messages[3].ID != messages[2].ID || messages[3].Text != "" {
				t.Fatal("answer receipt lost identity or contained private content")
			}
		})
	}
}

func TestStopWithdrawsMCPQuestionAndRequiresInterruptedTerminal(t *testing.T) {
	for _, test := range []struct {
		prompt string
		status string
	}{
		{"stop MCP", "cancelled"},
		{"stop MCP late resolution", "cancelled"},
		{"stop MCP wrong ID", "unknown"},
		{"stop MCP duplicate", "unknown"},
		{"stop MCP no terminal", "unknown"},
	} {
		t.Run(test.prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: test.prompt, StateDir: state}
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				choice := (*message.Options)[2].ID
				return []inputMessage{
					{Operation: "cancel"},
					{Operation: "answer", ID: message.ID, Choice: &choice},
				}, false
			})
			checkEvents(t, messages, test.status, "thread", "tool", "question", "done")
			if test.status == "cancelled" && messages[3].Text != "" {
				t.Fatalf("interrupted turn lost its continuation: %s", messages[3].Text)
			}
		})
	}
}

func TestMCPChoiceRequiresMatchingToolAndTurn(t *testing.T) {
	for _, prompt := range []string{"MCP other server", "MCP other turn", "MCP no tool"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
				if message.Type == "question" || message.Type == "answer_received" {
					t.Fatalf("unexpected prompt for %s", prompt)
				}
				return nil, false
			})
			if last := messages[len(messages)-1]; last.Type != "done" || last.Status != "unknown" {
				t.Fatalf("expected unconfirmed outcome: %+v", messages)
			}
		})
	}
}
