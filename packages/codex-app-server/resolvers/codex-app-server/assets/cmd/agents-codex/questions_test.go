package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const (
	fixtureAnswer                  = "  a temporary answer  "
	fixtureResolveAnsweredQuestion = "resolve the answered question after Stop"
	fixtureHoldAnsweredQuestion    = "leave the answered question unresolved after Stop"
	fixtureAskNextQuestion         = "ask a new question after Stop"
	fixtureQuestionMarker          = "AGENTS_CODEX_FIXTURE_QUESTION_MARKER"
)

func TestBridgeRelaysBoundedQuestionsAndExactAnswers(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "request user input", StateDir: state}
	var firstID string
	var chosen string
	messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
		if message.Type != "question" {
			return nil, false
		}
		if message.Options == nil || message.ID == "" {
			t.Fatalf("incomplete question projection: %+v", message)
		}
		options := *message.Options
		wrongChoice := "missing-choice"
		if firstID == "" {
			if message.Text != "Choose one option." || len(options) != 2 ||
				options[0].Label != "Alpha" || options[1].Label != "Beta" ||
				options[0].Description != "" || options[1].Description != "" ||
				options[0].ID == "" || options[1].ID == "" || options[0].ID == options[1].ID {
				t.Fatalf("incorrect choice projection: %+v", message)
			}
			firstID = message.ID
			chosen = options[0].ID
			empty := ""
			return []inputMessage{
				{Operation: "answer", ID: "some-other-question", Choice: &chosen},
				{Operation: "answer", ID: firstID, Choice: &wrongChoice},
				{Operation: "answer", ID: firstID, Text: &empty, Choice: &chosen},
				{Operation: "answer", ID: firstID, Choice: &chosen},
				{Operation: "answer", ID: firstID, Choice: &chosen},
			}, false
		}
		if options == nil || len(options) != 0 || message.Text != "Provide a short answer." || message.ID == firstID {
			t.Fatalf("incorrect free-text projection: %+v", message)
		}
		oversized := strings.Repeat("é", 2049)
		answer := fixtureAnswer
		return []inputMessage{
			{Operation: "answer", ID: firstID, Choice: &chosen},
			{Operation: "answer", ID: message.ID, Choice: &wrongChoice},
			{Operation: "answer", ID: message.ID, Text: &oversized},
			{Operation: "answer", ID: message.ID, Text: &answer},
		}, false
	})
	checkEvents(t, messages, "success", "thread", "question", "answer_received", "question", "answer_received", "done")
	for _, questionIndex := range []int{1, 3} {
		receipt := messages[questionIndex+1]
		if receipt.ID != messages[questionIndex].ID || receipt.Text != "" || receipt.Options != nil {
			t.Fatalf("answer receipt lost correlation or disclosed content: %+v", receipt)
		}
	}
	raw, err := json.Marshal(messages)
	if err != nil {
		t.Fatal(err)
	}
	for _, private := range []string{"native-question", "native-call", "native-header", "native-only-description", fixtureAnswer} {
		if strings.Contains(string(raw), private) {
			t.Fatalf("question stream exposed %q: %s", private, raw)
		}
	}
}

func TestBridgeStopsWhileWaitingForAnAnswer(t *testing.T) {
	for _, closeInput := range []bool{false, true} {
		name := "cancel"
		if closeInput {
			name = "eof"
		}
		t.Run(name, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: "request user input then stop", StateDir: state}
			messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
				if message.Type != "question" {
					return nil, false
				}
				if closeInput {
					return nil, true
				}
				return &inputMessage{Operation: "cancel"}, false
			})
			checkEvents(t, messages, "unknown", "thread", "question", "done")
			if !strings.Contains(messages[2].Text, "while it was waiting for an answer") {
				t.Fatalf("cancellation was not attributed to the pending question: %+v", messages[2])
			}
		})
	}
}

func TestBridgePreservesAnswerReceiptWhenStopping(t *testing.T) {
	for _, test := range []struct {
		name     string
		prompt   string
		status   string
		releases bool
	}{
		{name: "confirmed interrupt", prompt: fixtureResolveAnsweredQuestion, status: "cancelled", releases: true},
		{name: "missing resolution", prompt: fixtureHoldAnsweredQuestion, status: "unknown"},
		{name: "next question", prompt: fixtureAskNextQuestion, status: "unknown", releases: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			workspace, state := fakeEnvironment(t)
			workspace, err := filepath.EvalSymlinks(workspace)
			if err != nil {
				t.Fatal(err)
			}
			marker := filepath.Join(t.TempDir(), "answer")
			t.Setenv(fixtureQuestionMarker, marker)
			codex, err := codexExecutable()
			if err != nil {
				t.Fatal(err)
			}
			reader, writer := io.Pipe()
			defer reader.Close()
			defer writer.Close()
			output := newOutputStream(writer, nil)
			bridge, err := newAdapter(inputMessage{StateDir: state}, workspace, codex, output)
			if err != nil {
				t.Fatal(err)
			}

			ctx, stop := context.WithTimeout(context.Background(), 8*time.Second)
			defer stop()
			controls := make(chan inputMessage)
			finished := make(chan struct{})
			go func() {
				defer close(finished)
				defer writer.Close()
				result := bridge.run(ctx, ctx, appserversupervisor.PromptInput{Text: test.prompt}, controls)
				output.write(result)
				output.close()
			}()
			send := func(control inputMessage) {
				t.Helper()
				select {
				case controls <- control:
				case <-finished:
					t.Fatal("bridge stopped before accepting the control")
				case <-ctx.Done():
					t.Fatal("bridge did not receive the control")
				}
			}
			decoder := json.NewDecoder(reader)
			read := func() outputMessage {
				t.Helper()
				var message outputMessage
				if err := decoder.Decode(&message); err != nil {
					t.Fatal(err)
				}
				return message
			}

			thread := read()
			question := read()
			if question.Type != "question" || question.Options == nil || len(*question.Options) == 0 {
				t.Fatalf("fixture did not ask a choice question: %+v", question)
			}
			choice := (*question.Options)[0].ID
			send(inputMessage{Operation: "answer", ID: question.ID, Choice: &choice})
			send(inputMessage{Operation: "cancel"})
			// The second unbuffered Stop is received only after the bridge
			// handles the first. Codex has not received the resolution gate.
			send(inputMessage{Operation: "cancel"})
			receipt := read()
			if receipt.Type != "answer_received" || receipt.ID != question.ID {
				t.Fatalf("Stop lost the receipt for the submitted answer: %+v", receipt)
			}
			if test.releases {
				if err := os.WriteFile(marker+".release", nil, 0o600); err != nil {
					t.Fatal(err)
				}
			}

			completed := read()
			checkEvents(t, []outputMessage{thread, question, receipt, completed}, test.status, "thread", "question", "answer_received", "done")
			if test.prompt == fixtureHoldAnsweredQuestion && !strings.Contains(completed.Text, "did not resolve the submitted answer") {
				t.Fatalf("bridge did not reach the bounded resolution fallback: %+v", completed)
			}
			if test.status == "cancelled" {
				if _, err := os.Stat(marker + ".interrupt"); err != nil {
					t.Fatalf("native Codex did not receive the exact interrupt: %v", err)
				}
			}
			var extra outputMessage
			if err := decoder.Decode(&extra); !errors.Is(err, io.EOF) {
				t.Fatalf("unexpected output after terminal event: %+v, %v", extra, err)
			}
			<-finished
		})
	}
}

func TestBridgeRejectsUnsupportedQuestions(t *testing.T) {
	for _, test := range []struct {
		name     string
		prompt   string
		readOnly bool
	}{
		{name: "secret", prompt: "request secret input"},
		{name: "read only", prompt: "request user input", readOnly: true},
		{name: "competing activity", prompt: "unrelated question"},
	} {
		t.Run(test.name, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: test.prompt, StateDir: state, ReadOnly: test.readOnly}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "unknown", "thread", "done")
		})
	}
}

func TestBridgeClosesOnFailedAnswerDelivery(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "drop answer transport", StateDir: state}
	messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		if message.Type != "question" {
			return nil, false
		}
		choice := (*message.Options)[0].ID
		return &inputMessage{Operation: "answer", ID: message.ID, Choice: &choice}, false
	})
	checkEvents(t, messages, "unknown", "thread", "question", "done")
}

func sendFakeQuestion(encoder *json.Encoder, threadID, turnID string, requestID uint64, secret bool) error {
	questionID := "native-question-choice"
	summary := "Choose one\n  option."
	var options any = []map[string]string{
		{"label": " Alpha  ", "description": "native-only-description A"},
		{"label": "Beta", "description": "native-only-description B"},
	}
	if requestID == 81 {
		questionID = "native-question-text"
		summary = "Provide a short answer."
		options = nil
	}

	params := map[string]any{
		"threadId": threadID, "turnId": turnID, "itemId": "native-call-" + questionID, "autoResolutionMs": nil,
		"questions": []map[string]any{{
			"id": questionID, "header": "native-header", "question": summary,
			"options": options, "isOther": false, "isSecret": secret,
		}},
	}
	return encoder.Encode(fakeEnvelope{ID: &requestID, Method: "item/tool/requestUserInput", Params: params})
}

func verifyFakeAnswer(id uint64, raw json.RawMessage, expectedID uint64) error {
	var result struct {
		Answers map[string]struct {
			Answers []string `json:"answers"`
		} `json:"answers"`
	}
	questionID, expectedAnswer := "native-question-choice", " Alpha  "
	if expectedID == 81 {
		questionID, expectedAnswer = "native-question-text", fixtureAnswer
	}
	if id != expectedID || json.Unmarshal(raw, &result) != nil || len(result.Answers) != 1 ||
		!slices.Equal(result.Answers[questionID].Answers, []string{expectedAnswer}) {
		return errors.New("wrong or uncorrelated native question answer")
	}
	return nil
}
