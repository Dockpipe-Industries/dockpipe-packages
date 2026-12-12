package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/providersession"
)

func TestStableUserInputOtherSupportsChoiceCustomAndOrdinaryText(t *testing.T) {
	for _, test := range []struct {
		name         string
		options      string
		allowOther   bool
		textOnly     bool
		selectListed bool
		want         string
	}{
		{
			name: "listed choice", options: `[{"label":"Plan  A","description":"Details"}]`,
			allowOther: true, selectListed: true, want: "Plan  A",
		},
		{
			name: "custom text", options: `[{"label":"Plan A","description":"Details"}]`,
			allowOther: true, want: "  private custom text  ",
		},
		{
			name: "ordinary text", options: "null", textOnly: true, want: "  private ordinary text  ",
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, child, scanner := startStableUserInputTurn(t)
			params := `{"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","questions":[` +
				`{"id":"native-other-id","header":"Options","question":"Choose a plan","isOther":true,"options":` +
				test.options + `}]}`
			sendServerRequest(t, child, 77, "item/tool/requestUserInput", params)
			event := nextEvent(t, s)
			if event.Kind != providersession.EventUserInputRequested || event.UserInput == nil {
				t.Fatalf("stable custom input was rejected: %+v", event)
			}
			prompt, err := s.UserInputPrompt(context.Background(), *event.UserInput)
			kind := providersession.UserInputPromptSelectOne
			if test.textOnly {
				kind = providersession.UserInputPromptText
			}
			if err != nil || prompt.Kind != kind || prompt.AllowOther != test.allowOther || prompt.MaxTextBytes != 4096 {
				t.Fatalf("stable prompt projection = %+v, %v", prompt, err)
			}

			answer := providersession.UserInputResponse{
				Correlation: prompt.Correlation, PromptRef: prompt.PromptRef,
			}
			if test.selectListed {
				answer.SelectedOptionRefs = []string{prompt.Options[0].OptionRef}
			} else {
				answer.Text = test.want
			}
			done := make(chan error, 1)
			go func() { done <- s.RespondUserInput(context.Background(), answer) }()
			if !scanner.Scan() {
				t.Fatal("expected one stable user-input reply")
			}
			var wire struct {
				ID     uint64         `json:"id"`
				Result map[string]any `json:"result"`
			}
			want := map[string]any{"answers": map[string]any{
				"native-other-id": map[string]any{"answers": []string{test.want}},
			}}
			if err := json.Unmarshal(scanner.Bytes(), &wire); err != nil || wire.ID != 77 || !sameResult(wire.Result, want) {
				t.Fatalf("stable custom input reply = %s, %v", scanner.Text(), err)
			}
			if err := <-done; err != nil {
				t.Fatal(err)
			}
			s.audit.mu.Lock()
			audit, _ := json.Marshal(s.audit.document)
			s.audit.mu.Unlock()
			if strings.Contains(string(audit), test.want) || strings.Contains(string(audit), "native-other-id") {
				t.Fatalf("stable custom input leaked into the audit: %s", audit)
			}
		})
	}
}

func TestStableUserInputOtherRejectsInvalidFlags(t *testing.T) {
	for _, test := range []struct {
		name  string
		flags string
	}{
		{name: "null Other", flags: `"isOther":null`},
		{name: "numeric Other", flags: `"isOther":0`},
		{name: "string Other", flags: `"isOther":"true"`},
		{name: "secret", flags: `"isOther":true,"isSecret":true`},
		{name: "null secret", flags: `"isOther":true,"isSecret":null`},
		{name: "nonboolean secret", flags: `"isOther":true,"isSecret":"false"`},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, child, scanner := startStableUserInputTurn(t)
			params := `{"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","questions":[` +
				`{"id":"bad-flags","header":"Options","question":"Choose a plan","options":null,` + test.flags + `}]}`
			sendServerRequest(t, child, 77, "item/tool/requestUserInput", params)
			event := nextEvent(t, s)
			if event.State != providersession.StateDisconnected || event.Summary != string(DisconnectUnsupportedEvent) || scanner.Scan() {
				t.Fatalf("invalid stable input flag produced a prompt or native reply: %+v", event)
			}
		})
	}
}

func startStableUserInputTurn(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner) {
	t.Helper()
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	started := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "fixture-input")
		started <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-started; err != nil {
		t.Fatal(err)
	}
	if event := nextEvent(t, s); event.Summary != "turn_started" {
		t.Fatalf("expected a started stable turn: %+v", event)
	}
	return s, child, scanner
}
