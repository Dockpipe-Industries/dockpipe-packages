package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"testing"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

const fixtureQuestionForm = "request a mixed question form"
const fixtureFormAnswer = "  notes\u00a0file.txt  "

func sendFakeQuestionForm(encoder *json.Encoder, threadID, turnID string, id uint64) error {
	questions := []map[string]any{
		{
			"id": "native-mode", "isOther": true, "header": "Mode", "question": "Which mode?",
			"options": []map[string]string{
				{"label": "Details", "description": "List main points"},
				{"label": "  Details ", "description": "Include examples"},
			},
		},
		{
			"id": "native-source", "header": "Source", "question": "Which file?", "options": nil,
		},
	}
	params := map[string]any{
		"threadId": threadID, "turnId": turnID, "itemId": "native-form", "questions": questions,
	}
	return encoder.Encode(fakeEnvelope{ID: &id, Method: "item/tool/requestUserInput", Params: params})
}

func verifyFakeForm(id uint64, raw json.RawMessage, expected uint64) error {
	var result struct {
		Answers map[string]struct {
			Answers []string `json:"answers"`
		} `json:"answers"`
	}
	if expected == 0 || id != expected || json.Unmarshal(raw, &result) != nil || len(result.Answers) != 2 ||
		!slices.Equal(result.Answers["native-mode"].Answers, []string{"  Details "}) ||
		!slices.Equal(result.Answers["native-source"].Answers, []string{fixtureFormAnswer}) {
		return errors.New("wrong, partial or repeated native form response")
	}
	return nil
}

func TestBridgeQuestionFormRequiresOptIn(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: fixtureQuestionForm, StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "unknown", "thread", "done")
}

func TestBridgeQuestionForm(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: fixtureQuestionForm, StateDir: state, QuestionForms: true}
	messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
		if message.Type != "question" {
			return nil, false
		}
		if message.ID == "" || message.Text != "" || message.Options != nil || len(message.Fields) != 2 {
			t.Fatalf("invalid form projection: %+v", message)
		}
		mode, source := message.Fields[0], message.Fields[1]
		if !mode.AllowOther || source.AllowOther || mode.ID == "" || mode.ID == source.ID || source.ID == "" || mode.Header != "Mode" || mode.Text != "Which mode?" ||
			len(mode.Options) != 2 || mode.Options[0].Label != "Details" || mode.Options[0].ID == mode.Options[1].ID ||
			mode.Options[1].Label != `Quoted: "\u0020\u0020Details\u0020"` || mode.Options[1].Description != "Include examples" ||
			source.Header != "Source" || source.Text != "Which file?" || source.Options == nil || len(source.Options) != 0 {
			t.Fatalf("unexpected fields: %+v", message.Fields)
		}
		answer := func(fields ...fieldAnswer) inputMessage {
			raw, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			return inputMessage{Operation: "answer", ID: message.ID, Answers: raw}
		}
		text := fixtureFormAnswer
		choice := fieldAnswer{ID: mode.ID, Choice: &mode.Options[1].ID}
		file := fieldAnswer{ID: source.ID, Text: &text}
		wrong := "missing"
		stale := answer(choice, file)
		stale.ID = "stale"
		mixed := answer(choice, file)
		mixed.Text = &text
		return []inputMessage{
			stale, mixed, answer(file, choice), answer(choice), answer(choice, choice),
			answer(fieldAnswer{ID: mode.ID, Choice: &wrong}, file),
			answer(choice, file), answer(choice, file),
		}, false
	})
	checkEvents(t, messages, "success", "thread", "question", "answer_received", "done")
	if messages[2].ID != messages[1].ID {
		t.Fatal("missing form correlation")
	}
	raw, err := json.Marshal(messages)
	if err != nil || bytes.Contains(raw, []byte("native-")) || bytes.Contains(raw, []byte(fixtureFormAnswer)) {
		t.Fatal("form exposed native identifiers or response content")
	}
}

func TestFullQuestionFormFitsOutputFrame(t *testing.T) {
	message := outputMessage{Type: "question", ID: "form"}
	for range 8 {
		field := questionField{ID: strings.Repeat("a", 128), Header: strings.Repeat("<", 128), Text: strings.Repeat("&", 512)}
		for range 16 {
			field.Options = append(field.Options, questionOption{
				ID:          strings.Repeat("b", 128),
				Label:       strings.Repeat(">", 128),
				Description: strings.Repeat("&", 512),
			})
		}
		message.Fields = append(message.Fields, field)
	}
	var buffer bytes.Buffer
	output := newOutputStream(&buffer, func() {})
	output.write(message)
	if !output.close() || buffer.Len() == 0 || buffer.Len() > maxOutputLineBytes {
		t.Fatalf("form exceeds a single JSONL frame: %d", buffer.Len())
	}
}

func TestFieldAnswerRejectsAmbiguousPayloads(t *testing.T) {
	for _, raw := range []string{
		`{"id":"a","id":"b","text":"file"}`,
		`{"id":"a","text":"old","text":"new"}`,
		`{"id":"a","choice":"yes","text":null}`,
		`{"id":"a","Choice":"yes"}`,
		`{"id":"a","choice":"yes","text":"No"}`,
		`{"id":"a","text":"file","nested":[]}`,
		`{"id":"a","text":"file"`,
	} {
		if _, ok := readFieldAnswer(json.NewDecoder(strings.NewReader(raw))); ok {
			t.Errorf("accepted ambiguous answer %s", raw)
		}
	}
}

func TestSingleQuestionWithCustomAnswerUsesForm(t *testing.T) {
	q := question{
		id: "request-id",
		prompt: providersession.UserInputPrompt{
			Correlation: providersession.Correlation{
				ProcessIncarnationID: "process", ConnectionID: "connection", SessionID: "session",
				InteractionID: "turn", ActivityID: "item", RequestID: "request", DecisionID: "decision",
			},
			PromptRef: "field", Summary: "Which format?", Header: "Format",
			Kind: providersession.UserInputPromptSelectOne, AllowOther: true,
			MaxTextBytes: 4096, MaxSelections: 1,
			Options: []providersession.UserInputOption{{OptionRef: "brief", Label: "Brief"}},
		},
	}
	var buffer bytes.Buffer
	output := newOutputStream(&buffer, func() {})
	q.show(output)
	var event outputMessage
	if !output.close() || json.Unmarshal(buffer.Bytes(), &event) != nil || len(event.Fields) != 1 || !event.Fields[0].AllowOther {
		t.Fatal("missing single-field form")
	}
	message := inputMessage{Operation: "answer", ID: q.id, Answers: json.RawMessage(`[{"id":"field","text":"Custom answer"}]`)}
	response, ok := q.response(message)
	if !ok || response.Text != "Custom answer" || len(response.SelectedOptionRefs) != 0 {
		t.Fatal("expected a custom text answer only")
	}
	q.prompt.AllowOther = false
	q.prompt.MaxTextBytes = 0
	if _, ok := q.response(message); ok {
		t.Fatal("accepted a custom answer on a restricted choice")
	}
}

func TestChoiceLabelsKeepTheirReferences(t *testing.T) {
	long := strings.Repeat("界", 42) + "US"
	prompt := providersession.UserInputPrompt{
		Options: []providersession.UserInputOption{
			{OptionRef: "one", Label: "us"},
			{OptionRef: "two", Label: " \u200bUS ", Description: "Country"},
			{OptionRef: "three", Label: "[2] US"},
			{OptionRef: "four", Label: long},
			{OptionRef: "five", Label: strings.ToLower(long)},
			{OptionRef: "six", Label: "\u200b"},
			{OptionRef: "seven", Label: "Option 6"},
		},
	}
	options := projectField(prompt).Options
	if options[0].Label != "us" || options[1].Label != "[3] US" || options[2].Label != "[2] US" ||
		options[5].Label != "Option 6" || options[6].Label != "[7] Option 6" {
		t.Fatalf("unexpected display labels: %+v", options)
	}
	for index, option := range options {
		native := prompt.Options[index]
		if option.ID != native.OptionRef || option.Description != native.Description ||
			!utf8.ValidString(option.Label) || len(option.Label) > 128 || containsLabel(options[:index], option.Label) {
			t.Fatalf("invalid projection %+v for %+v", option, native)
		}
	}
}
