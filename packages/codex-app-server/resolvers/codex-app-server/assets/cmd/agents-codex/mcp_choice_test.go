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
	field := "format"
	message := "Pick a format."
	property := map[string]any{"type": "string", "enum": []string{"plain", "cancel"}}
	if strings.HasPrefix(prompt, "MCP boolean ") {
		field = "compact"
		message = "Use compact output?"
		property = map[string]any{"type": "boolean"}
	} else if prompt == "MCP string false" {
		property = map[string]any{"type": "string", "enum": []string{"false", "true"}}
	}
	required := []string{field}
	properties := map[string]any{field: property}
	if strings.HasPrefix(prompt, "MCP list ") {
		required = []string{}
		properties[field] = map[string]any{
			"type":    "array",
			"default": []string{"plain"},
			"items": map[string]any{
				"type": "string",
				"enum": []string{"plain", "cancel"},
			},
		}
	}
	if strings.HasPrefix(prompt, "MCP pair ") {
		required = append(required, "compact")
		properties["compact"] = map[string]any{"type": "boolean"}
	}
	schema := map[string]any{"type": "object", "required": required, "properties": properties}
	if prompt == "MCP unknown dialect" {
		schema["$schema"] = "https://example.invalid/schema"
	} else if strings.HasPrefix(prompt, "MCP pair ") {
		schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
	}
	params := map[string]any{
		"threadId": threadID, "turnId": turnID, "serverName": server,
		"mode": "form", "message": message, "requestedSchema": schema,
	}
	return encoder.Encode(fakeEnvelope{ID: &id, Method: "mcpServer/elicitation/request", Params: params})
}

func verifyFakeMCPChoice(prompt string, id uint64, raw json.RawMessage) error {
	expected := map[string]string{
		"MCP list accept":     `{"action":"accept","content":{"format":["plain","cancel"]}}`,
		"MCP list empty":      `{"action":"accept","content":{"format":[]}}`,
		"MCP list omit":       `{"action":"accept","content":{}}`,
		"MCP list decline":    `{"action":"decline"}`,
		"MCP list cancel":     `{"action":"cancel"}`,
		"MCP pair accept":     `{"action":"accept","content":{"compact":false,"format":"cancel"}}`,
		"MCP pair decline":    `{"action":"decline"}`,
		"MCP pair cancel":     `{"action":"cancel"}`,
		"MCP decline":         `{"action":"decline"}`,
		"MCP cancel":          `{"action":"cancel"}`,
		"MCP accept":          `{"action":"accept","content":{"format":"cancel"}}`,
		"MCP boolean true":    `{"action":"accept","content":{"compact":true}}`,
		"MCP boolean false":   `{"action":"accept","content":{"compact":false}}`,
		"MCP boolean decline": `{"action":"decline"}`,
		"MCP boolean cancel":  `{"action":"cancel"}`,
		"MCP string false":    `{"action":"accept","content":{"format":"false"}}`,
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

func TestMCPListAnswersPreserveOmissionAndEmptySelection(t *testing.T) {
	for prompt, label := range map[string]string{
		"MCP list accept":  `Send: {"format":["plain","cancel"]}`,
		"MCP list empty":   `Send: {"format":[]}`,
		"MCP list omit":    "Accept with no fields: {}",
		"MCP list decline": "Decline request",
		"MCP list cancel":  "Cancel request",
	} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				if message.Options == nil || len(*message.Options) != 7 || !strings.Contains(message.Text, "format (optional)") ||
					!strings.Contains(message.Text, `Server defaults (not selected): {"format":["plain"]}`) {
					t.Fatalf("unexpected list question %+v", message)
				}
				for _, option := range *message.Options {
					if option.Label == label {
						answer := inputMessage{Operation: "answer", ID: message.ID, Choice: &option.ID}
						stale := answer
						stale.ID = "expired"
						return []inputMessage{stale, answer, answer}, false
					}
				}
				t.Fatalf("missing reviewed choice %q", label)
				return nil, false
			})
			checkEvents(t, messages, "success", "thread", "tool", "question", "answer_received", "tool", "done")
		})
	}
}

func TestMCPCombinedChoiceRequiresOneCompleteReviewedAnswer(t *testing.T) {
	for prompt, choice := range map[string]int{"MCP pair accept": 4, "MCP pair decline": 0, "MCP pair cancel": 1} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				if !strings.Contains(message.Text, "MCP server local-tools · Tool format · Fields format, compact.") ||
					message.Options == nil || len(*message.Options) != 6 {
					t.Fatalf("unexpected combined question %+v", message)
				}
				labels := []string{
					"Decline request", "Cancel request",
					`Send: {"compact":false,"format":"plain"}`,
					`Send: {"compact":true,"format":"plain"}`,
					`Send: {"compact":false,"format":"cancel"}`,
					`Send: {"compact":true,"format":"cancel"}`,
				}
				for index, option := range *message.Options {
					if option.Label != labels[index] {
						t.Fatalf("unexpected label %q", option.Label)
					}
				}
				selected := (*message.Options)[choice].ID
				answer := inputMessage{Operation: "answer", ID: message.ID, Choice: &selected}
				stale := answer
				stale.ID = "expired"
				return []inputMessage{stale, answer, answer}, false
			})
			checkEvents(t, messages, "success", "thread", "tool", "question", "answer_received", "tool", "done")
		})
	}
}

func TestMCPBooleanAnswersPreserveTypeAndAction(t *testing.T) {
	for _, test := range []struct {
		prompt string
		label  string
	}{
		{"MCP boolean false", "Send boolean: false"},
		{"MCP boolean true", "Send boolean: true"},
		{"MCP boolean decline", "Decline request"},
		{"MCP boolean cancel", "Cancel request"},
		{"MCP string false", "Send value: false"},
	} {
		t.Run(test.prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: test.prompt, StateDir: state}
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				if message.Options == nil || len(*message.Options) != 4 {
					t.Fatal("expected four explicit options")
				}
				if strings.HasPrefix(test.prompt, "MCP boolean ") &&
					!strings.Contains(message.Text, "MCP server local-tools · Tool format · Field compact.") {
					t.Fatal("missing boolean request origin")
				}
				for _, option := range *message.Options {
					if option.Label == test.label {
						answer := inputMessage{Operation: "answer", ID: message.ID, Choice: &option.ID}
						return []inputMessage{answer, answer}, false
					}
				}
				t.Fatalf("missing choice %q", test.label)
				return nil, false
			})
			checkEvents(t, messages, "success", "thread", "tool", "question", "answer_received", "tool", "done")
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
	for _, prompt := range []string{"MCP other server", "MCP other turn", "MCP no tool", "MCP unknown dialect"} {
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
