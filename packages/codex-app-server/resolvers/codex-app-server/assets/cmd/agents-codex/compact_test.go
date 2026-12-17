package main

import (
	"encoding/json"
	"io"
	"strings"
	"testing"
)

func fixtureCompactionEstimate(threadID, turnID string) map[string]any {
	counts := func(total int) map[string]int {
		return map[string]int{
			"totalTokens": total, "inputTokens": 0, "outputTokens": 0,
			"cachedInputTokens": 0, "reasoningOutputTokens": 0,
		}
	}
	return map[string]any{
		"threadId": threadID, "turnId": turnID,
		"tokenUsage": map[string]any{"total": counts(0), "last": counts(4130)},
	}
}

func TestCompactRequiresConfirmedContinuation(t *testing.T) {
	const frame = `{"v":1,"op":"compact","thread":"thread-fixture","confirm_provider":true,"read_only":false,"state_dir":"state"}`
	request, _, err := decodeInitialFrame([]byte(frame))
	if err != nil || request.Operation != "compact" || request.Thread != "thread-fixture" {
		t.Fatalf("valid frame rejected: %v", err)
	}
	for _, change := range [][2]string{
		{`"confirm_provider":true`, `"confirm_provider":false`},
		{`"confirm_provider":true`, `"confirm_provider":null`},
		{`"confirm_provider":true`, `"prompt":"not a prompt"`},
		{`"thread-fixture"`, `""`},
		{`"thread-fixture"`, `"other","thread":"thread-fixture"`},
		{`"read_only":false,`, ""},
		{`"read_only":false`, `"read_only":0`},
		{`"state_dir":"state"`, `"state_dir":"state","review":{}`},
		{`"state_dir":"state"`, `"state_dir":"state","model":"invalid model"`},
	} {
		invalid := strings.Replace(frame, change[0], change[1], 1)
		if _, _, err := decodeInitialFrame([]byte(invalid)); err == nil {
			t.Errorf("accepted %s", invalid)
		}
	}
}

func TestBridgeCompactPreservesContinuation(t *testing.T) {
	_, state := fakeEnvironment(t)
	prompt := inputMessage{Version: 1, Operation: "start", StateDir: state, Prompt: "server startup", Reasoning: "low"}
	controls := func(outputMessage) (*inputMessage, bool) { return nil, false }
	first := scriptedTurn(t, prompt, controls)
	thread := first[0].Thread
	if thread != "thread-fixture" {
		t.Fatalf("missing original claim: %+v", first)
	}
	compact := func(readOnly bool) []outputMessage {
		return scriptedTurnWithInput(t, func(writer io.Writer) error {
			return json.NewEncoder(writer).Encode(map[string]any{
				"v": 1, "op": "compact", "thread": thread, "state_dir": state,
				"confirm_provider": true, "read_only": readOnly,
			})
		}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	}
	if invalid := compact(true); len(invalid) != 1 || invalid[0].Status != "failure" {
		t.Fatalf("policy change was accepted: %+v", invalid)
	}
	messages := compact(false)
	done := messages[len(messages)-1]
	if messages[0].Thread != thread || done.Status != "success" || done.Thread != thread || done.Text != "Context compacted." {
		t.Fatalf("unconfirmed compaction: %+v", messages)
	}
	for _, message := range messages {
		if message.Type == "delta" || message.Type == "usage" {
			t.Fatal("compaction produced an assistant reply or reported an estimate as usage")
		}
	}
	t.Setenv("AGENTS_CODEX_FIXTURE_COMPACTED", "1")
	prompt.Thread = thread
	prompt.Prompt = "resume with no deltas"
	next := scriptedTurn(t, prompt, controls)
	checkEvents(t, next, "success", "thread", "delta", "usage", "done")
	if done := next[len(next)-1]; next[0].Thread != thread || done.Status != "success" {
		t.Fatalf("continuation failed: %+v", next)
	}
	t.Setenv("AGENTS_CODEX_FIXTURE_COMPACTED", "interrupted")
	afterStop := scriptedTurn(t, prompt, controls)
	checkEvents(t, afterStop, "success", "thread", "delta", "usage", "done")
	if afterStop[2].RunTokens != nil {
		t.Fatal("prior usage leaked into resumed run")
	}
}
