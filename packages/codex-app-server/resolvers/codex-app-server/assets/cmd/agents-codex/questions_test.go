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

	"dockpipe.packages/codex-app-server/providersession"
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
				options[0].Label != "View details" || options[1].Label != "Beta" ||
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
		name        string
		prompt      string
		status      string
		releases    bool
		holdReceipt bool
	}{
		{name: "confirmed interrupt", prompt: fixtureResolveAnsweredQuestion, status: "cancelled", releases: true},
		{name: "missing resolution", prompt: fixtureHoldAnsweredQuestion, status: "unknown"},
		{name: "resolved without local receipt", prompt: fixtureResolveAnsweredQuestion, status: "unknown", holdReceipt: true},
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
			events := make(chan providersession.Event)
			successorReceived := make(chan struct{})
			resolutionReceived := make(chan struct{})
			go func() {
				questions := 0
				var firstQuestion providersession.Correlation
				for {
					var event providersession.Event
					select {
					case event = <-bridge.supervisor.Events():
					case <-ctx.Done():
						return
					}
					select {
					case events <- event:
					case <-ctx.Done():
						return
					}
					if event.Kind == providersession.EventUserInputRequested {
						questions++
						if questions == 1 {
							firstQuestion = event.Correlation
						} else if questions == 2 {
							close(successorReceived)
						}
					}
					if event.Summary == "user_input_resolved" && event.Correlation == firstQuestion {
						close(resolutionReceived)
					}
				}
			}()
			deliveryFinished := make(chan error, 1)
			releaseReceipt := make(chan struct{})
			answer := func(ctx context.Context, response providersession.UserInputResponse) <-chan error {
				native := bridge.answer(ctx, response)
				receipt := make(chan error, 1)
				go func() {
					err := <-native
					deliveryFinished <- err
					select {
					case <-releaseReceipt:
						receipt <- err
					case <-ctx.Done():
					}
				}()
				return receipt
			}
			finished := make(chan struct{})
			go func() {
				defer close(finished)
				defer writer.Close()
				result := bridge.runTurn(ctx, ctx, turnPrompt{text: test.prompt}, controls, events, answer)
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
			// The second unbuffered Stop proves the first was handled.
			// The bridge's local answer result is still held at this point.
			send(inputMessage{Operation: "cancel"})
			select {
			case err := <-deliveryFinished:
				if err != nil {
					t.Fatalf("native answer delivery failed: %v", err)
				}
			case <-ctx.Done():
				t.Fatal("native answer delivery did not finish")
			}
			if test.prompt == fixtureAskNextQuestion || test.holdReceipt {
				if err := os.WriteFile(marker+".release", nil, 0o600); err != nil {
					t.Fatal(err)
				}
			}
			if test.prompt == fixtureAskNextQuestion {
				if err := waitForFixtureMarker(marker + ".next"); err != nil {
					t.Fatal("native Codex did not send the successor question")
				}
				select {
				case <-successorReceived:
				case <-ctx.Done():
					t.Fatal("bridge did not receive the successor question")
				}
			}
			messages := []outputMessage{thread, question}
			expectedTypes := []string{"thread", "question"}
			if test.holdReceipt {
				select {
				case <-resolutionReceived:
				case <-ctx.Done():
					t.Fatal("bridge did not receive the native answer resolution")
				}
			} else {
				close(releaseReceipt)
				receipt := read()
				if receipt.Type != "answer_received" || receipt.ID != question.ID {
					t.Fatalf("Stop lost the receipt for the submitted answer: %+v", receipt)
				}
				messages = append(messages, receipt)
				expectedTypes = append(expectedTypes, "answer_received")
			}
			if test.releases && test.prompt != fixtureAskNextQuestion {
				if err := os.WriteFile(marker+".release", nil, 0o600); err != nil {
					t.Fatal(err)
				}
			}

			completed := read()
			messages = append(messages, completed)
			expectedTypes = append(expectedTypes, "done")
			checkEvents(t, messages, test.status, expectedTypes...)
			if test.prompt == fixtureHoldAnsweredQuestion && !strings.Contains(completed.Text, "did not resolve the submitted answer") {
				t.Fatalf("bridge did not reach the bounded resolution fallback: %+v", completed)
			}
			if test.prompt == fixtureAskNextQuestion && !strings.Contains(completed.Text, "while it was waiting for an answer") {
				t.Fatalf("bridge did not stop on the unanswered successor question: %+v", completed)
			}
			if test.holdReceipt && !strings.Contains(completed.Text, "Codex resolved the submitted answer. The local answer receipt could not be confirmed") {
				t.Fatalf("bridge did not distinguish native resolution and the unconfirmed receipt: %+v", completed)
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

func TestQuestionExpiryDrainsOnlyPublishedEventsBeforeCompletingHandoff(t *testing.T) {
	correlation := providersession.Correlation{RequestID: "submitted-question"}
	events := make(chan providersession.Event, 3)
	events <- providersession.Event{Summary: "thread_active"}
	events <- providersession.Event{Summary: "user_input_resolved", Correlation: correlation}
	events <- providersession.Event{Kind: providersession.EventUserInputRequested, Summary: "user_input_requested"}
	answer := make(chan error, 1)
	answer <- nil

	var handled []string
	var matched bool
	drainStopHandoff(events, func(event providersession.Event) {
		handled = append(handled, event.Summary)
		if event.Summary == "thread_active" {
			events <- providersession.Event{Summary: "newly_published"}
		}
		if event.Summary == "user_input_resolved" {
			matched = event.Correlation == correlation
		}
	}, answer, func(err error) {
		if err != nil {
			t.Fatal(err)
		}
		handled = append(handled, "answer_received")
	})

	if !matched || !slices.Equal(handled, []string{"thread_active", "user_input_resolved", "user_input_requested", "answer_received"}) {
		t.Fatalf("question expiry dropped or reordered published events: %v", handled)
	}
	if len(events) != 1 || (<-events).Summary != "newly_published" {
		t.Fatal("question expiry drained beyond its initial queue snapshot")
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
		{"label": " View\u200b details  ", "description": "native-only-description A"},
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
	questionID, expectedAnswer := "native-question-choice", " View\u200b details  "
	if expectedID == 81 {
		questionID, expectedAnswer = "native-question-text", fixtureAnswer
	}
	if id != expectedID || json.Unmarshal(raw, &result) != nil || len(result.Answers) != 1 ||
		!slices.Equal(result.Answers[questionID].Answers, []string{expectedAnswer}) {
		return errors.New("wrong or uncorrelated native question answer")
	}
	return nil
}

func TestStopExpiryDrainsQueuedInterruptionAndIdle(t *testing.T) {
	events := make(chan providersession.Event, 2)
	events <- providersession.Event{Summary: "turn_interrupted"}
	events <- providersession.Event{Summary: "thread_idle"}
	var received []string
	drainStopHandoff(events, func(event providersession.Event) {
		received = append(received, event.Summary)
	}, nil, nil)
	if !slices.Equal(received, []string{"turn_interrupted", "thread_idle"}) {
		t.Fatalf("lost queued terminal evidence: %v", received)
	}
}
