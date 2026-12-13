package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/providersession"
)

const mixedUserInputForm = `{"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","questions":[` +
	`{"id":"native-answer-first","header":"  First\n header ","question":"Choose the deployment.","options":[` +
	`{"label":"Plan  A","description":"First\n option detail"},{"label":"Plan B","description":"Second detail"}]},` +
	`{"id":"native-answer-text","header":"Context","question":"Provide a reason.","options":null},` +
	`{"id":"native-answer-last","header":"Confirmation","question":"Choose a final action.","options":[` +
	`{"label":"Plan  A","description":"Final detail"},{"label":"Plan B","description":"Alternate detail"}]}]}`

func TestUserInputFormDeliversOneExactNativeResponse(t *testing.T) {
	s, child, scanner, _, _ := startApprovalTurn(t)
	sendServerRequest(t, child, 63, "item/tool/requestUserInput", mixedUserInputForm)
	event := nextEvent(t, s)
	if event.Kind != providersession.EventUserInputRequested || event.UserInput == nil {
		t.Fatalf("mixed form did not request input: %+v", event)
	}
	request := *event.UserInput
	prompt, err := s.UserInputPrompt(context.Background(), request)
	if err != nil || prompt.Header != "First header" || len(prompt.Options) != 2 ||
		prompt.Options[0].Description != "First option detail" || len(prompt.Additional) != 2 {
		t.Fatalf("mixed form projection was incomplete: %+v, %v", prompt, err)
	}
	text, choice := prompt.Additional[0], prompt.Additional[1]
	if text.Kind != providersession.UserInputPromptText || choice.Kind != providersession.UserInputPromptSelectOne ||
		text.Correlation != request.Correlation || choice.Correlation != request.Correlation ||
		choice.Options[0].OptionRef == prompt.Options[0].OptionRef {
		t.Fatalf("additional questions lost their own answer boundaries: %+v", prompt.Additional)
	}

	prompt.Additional[0].Header = "changed"
	prompt.Additional[1].Options[0].Description = "changed"
	prompt, err = s.UserInputPrompt(context.Background(), request)
	if err != nil || prompt.Additional[0].Header != "Context" || prompt.Additional[1].Options[0].Description != "Final detail" {
		t.Fatal("form lookup allowed mutation of pending questions")
	}
	promptData, err := json.Marshal(prompt)
	if err != nil || strings.Contains(string(promptData), "native-answer-") {
		t.Fatalf("native question identity escaped the supervisor: %s, %v", promptData, err)
	}

	response := providersession.UserInputResponse{
		Correlation: request.Correlation, PromptRef: request.PromptRef,
		SelectedOptionRefs: []string{prompt.Options[0].OptionRef},
		Additional: []providersession.UserInputResponse{
			{Correlation: request.Correlation, PromptRef: text.PromptRef, Text: "  private reason  "},
			{Correlation: request.Correlation, PromptRef: choice.PromptRef, SelectedOptionRefs: []string{choice.Options[1].OptionRef}},
		},
	}
	done := make(chan error, 1)
	go func() { done <- s.RespondUserInput(context.Background(), response) }()
	if !scanner.Scan() {
		t.Fatal("expected a private form response")
	}
	var wire struct {
		ID     uint64         `json:"id"`
		Result map[string]any `json:"result"`
	}
	want := map[string]any{"answers": map[string]any{
		"native-answer-first": map[string]any{"answers": []string{"Plan  A"}},
		"native-answer-text":  map[string]any{"answers": []string{"  private reason  "}},
		"native-answer-last":  map[string]any{"answers": []string{"Plan B"}},
	}}
	if err := json.Unmarshal(scanner.Bytes(), &wire); err != nil || wire.ID != 63 || !sameResult(wire.Result, want) {
		t.Fatalf("native form reply = %s, err = %v", scanner.Text(), err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}

	s.mu.RLock()
	pending := s.lifecycle.pending
	retained := pending == nil || pending.prompt != nil || pending.input != nil || !pending.decisionInFlight
	s.mu.RUnlock()
	if retained {
		t.Fatal("the supervisor retained or prematurely disposed of the pending form")
	}
	sendNotification(t, child, "serverRequest/resolved", `{"threadId":"thread-1","requestId":63}`)
	resolution := nextEvent(t, s)
	if resolution.State != providersession.StateRunning || resolution.Summary != "user_input_resolved" ||
		resolution.Correlation != request.Correlation {
		t.Fatalf("form resolution did not preserve the request correlation: %+v", resolution)
	}

	s.audit.mu.Lock()
	audit, _ := json.Marshal(s.audit.document)
	s.audit.mu.Unlock()
	requested, _ := json.Marshal(event)
	resolved, _ := json.Marshal(resolution)
	for _, private := range []string{
		"native-answer-", "private reason", "Plan  A", "First header", "First option detail", text.PromptRef, choice.Options[1].OptionRef,
	} {
		for _, encoded := range [][]byte{requested, resolved, audit} {
			if strings.Contains(string(encoded), private) {
				t.Fatalf("form data %q leaked into an event or the audit: %s", private, encoded)
			}
		}
	}

	if err := s.RespondUserInput(context.Background(), response); !errors.Is(err, ErrUserInputResponseUnavailable) {
		t.Fatalf("completed form accepted a replay: %v", err)
	}
	disconnected := nextEvent(t, s)
	if disconnected.State != providersession.StateDisconnected || scanner.Scan() {
		t.Fatal("the form emitted more than one provider response")
	}
}

func TestUserInputFormRejectsIncompleteResponseWithoutWriting(t *testing.T) {
	s, child, scanner, _, _ := startApprovalTurn(t)
	sendServerRequest(t, child, 63, "item/tool/requestUserInput", mixedUserInputForm)
	event := nextEvent(t, s)
	if event.UserInput == nil {
		t.Fatalf("mixed form did not request input: %+v", event)
	}
	prompt, err := s.UserInputPrompt(context.Background(), *event.UserInput)
	if err != nil {
		t.Fatal(err)
	}
	response := providersession.UserInputResponse{
		Correlation: prompt.Correlation, PromptRef: prompt.PromptRef,
		SelectedOptionRefs: []string{prompt.Options[0].OptionRef},
	}
	if err := s.RespondUserInput(context.Background(), response); !errors.Is(err, ErrUserInputResponseRejected) {
		t.Fatalf("incomplete form did not fail closed: %v", err)
	}
	disconnected := nextEvent(t, s)
	if disconnected.Summary != string(DisconnectDecisionRejected) || scanner.Scan() {
		t.Fatal("the supervisor answered the first question of an incomplete form")
	}
}

func TestUserInputFormRejectsUnsafeOrDuplicateAdditionalQuestions(t *testing.T) {
	first := `{"id":"native-first","header":"First","question":"Continue?","options":null}`
	for _, test := range []struct {
		name     string
		question string
	}{
		{name: "duplicate ID", question: first},
		{name: "secret", question: `{"id":"native-next","header":"Next","question":"Continue?","isSecret":true}`},
		{name: "other", question: `{"id":"native-next","header":"Next","question":"Continue?","isOther":true}`},
		{name: "invalid description", question: `{"id":"native-next","header":"Next","question":"Continue?","options":[{"label":"Yes","description":"private\u202e"}]}`},
		{
			name: "oversized description",
			question: `{"id":"native-next","header":"Next","question":"Continue?","options":[{"label":"Yes","description":` +
				quoteJSON(strings.Repeat("x", 513)) + `}]}`,
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, child, scanner, _, _ := startApprovalTurn(t)
			params := `{"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","questions":[` + first + "," + test.question + "]}"
			sendServerRequest(t, child, 63, "item/tool/requestUserInput", params)
			disconnected := nextEvent(t, s)
			if disconnected.State != providersession.StateDisconnected || disconnected.Summary != string(DisconnectUnsupportedEvent) || scanner.Scan() {
				t.Fatal("invalid additional question produced a partial form or reply")
			}
		})
	}
}

func TestUserInputFormBoundsNativeQuestions(t *testing.T) {
	var rawQuestions []json.RawMessage
	for index := 0; index < providersession.MaxUserInputQuestions; index++ {
		rawQuestions = append(rawQuestions, json.RawMessage(fmt.Sprintf(
			`{"id":"native-%d","header":"Header","question":"Provide context","options":null}`, index,
		)))
	}
	questions, ok := parseProviderUserInputQuestions(rawQuestions, false)
	if !ok || len(questions) != providersession.MaxUserInputQuestions {
		t.Fatal("native form at the question limit was rejected")
	}
	extra := json.RawMessage(`{"id":"native-over-limit","header":"Header","question":"Provide context","options":null}`)
	if _, ok := parseProviderUserInputQuestions(append(rawQuestions, extra), false); ok {
		t.Fatal("native form beyond the question limit was accepted")
	}
	if _, ok := parseProviderUserInputQuestions(nil, false); ok {
		t.Fatal("empty native form was accepted")
	}
}

func TestUserInputSingleQuestionKeepsLegacyOptionWithUnsuitableDescription(t *testing.T) {
	s, child, _, _, _ := startApprovalTurn(t)
	params := `{"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","questions":[{"id":"single","header":"Header","question":"Continue?","options":[{"label":"Yes","description":` +
		quoteJSON(strings.Repeat("x", 513)) + `}]}]}`
	sendServerRequest(t, child, 63, "item/tool/requestUserInput", params)
	event := nextEvent(t, s)
	if event.UserInput == nil {
		t.Fatalf("single question with legacy option was rejected: %+v", event)
	}
	prompt, err := s.UserInputPrompt(context.Background(), *event.UserInput)
	if err != nil || len(prompt.Options) != 1 || prompt.Options[0].Label != "Yes" ||
		prompt.Options[0].Description != "" || len(prompt.Additional) != 0 {
		t.Fatalf("single-question compatibility projection = %+v, %v", prompt, err)
	}
}
