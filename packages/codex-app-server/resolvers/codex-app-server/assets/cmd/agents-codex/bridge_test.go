package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/appserversupervisor"
	"dockpipe.packages/codex-app-server/providersession"
)

func TestMain(m *testing.M) {
	if len(os.Args) == 5 && os.Args[1] == "hold-claim-fixture" {
		if err := holdClaimFixture(os.Args[2], os.Args[3], os.Args[4]); err != nil {
			os.Exit(1)
		}
		os.Exit(0)
	}
	if len(os.Args) > 1 && os.Args[1] == "app-server" {
		fakeServer := runFakeCodex
		if os.Getenv(fixtureInspectionMode) != "" {
			fakeServer = runFakeInspection
		}
		if err := fakeServer(); err != nil {
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// Each fixture uses the actual child-process and JSONL paths. The inherited
// test binary's App Server branch is deterministic and has no provider access.
func fakeEnvironment(t *testing.T) (string, string) {
	t.Helper()
	bin := t.TempDir()
	workspace := t.TempDir()
	state := filepath.Join(t.TempDir(), "provider-state")
	fixture := "codex"
	if runtime.GOOS == "windows" {
		fixture += ".exe"
	}
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(executable)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bin, fixture), data, 0o700); err != nil {
		t.Fatal(err)
	}
	original, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(workspace); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.Chdir(original); err != nil {
			t.Error(err)
		}
	})
	t.Setenv("PATH", bin)
	t.Setenv("DOCKPIPE_AGENTS_CODEX_BIN", "")
	return workspace, state
}

func scriptedTurn(t *testing.T, start inputMessage, controls func(outputMessage) (*inputMessage, bool)) []outputMessage {
	t.Helper()
	return scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
		control, closeInput := controls(message)
		if control != nil {
			return []inputMessage{*control}, closeInput
		}
		return nil, closeInput
	})
}

func scriptedTurnWithControls(t *testing.T, start inputMessage, controls func(outputMessage) ([]inputMessage, bool)) []outputMessage {
	t.Helper()
	return scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(start)
	}, controls)
}

func scriptedTurnWithInput(t *testing.T, writeStart func(io.Writer) error, controls func(outputMessage) ([]inputMessage, bool)) []outputMessage {
	t.Helper()
	input, inputWriter := io.Pipe()
	result, outputWriter := io.Pipe()
	done := make(chan struct{})
	ctx, stop := context.WithTimeout(context.Background(), 8*time.Second)
	defer stop()
	defer input.Close()
	defer inputWriter.Close()
	defer result.Close()
	defer outputWriter.Close()
	go func() {
		defer close(done)
		defer outputWriter.Close()
		stream := newOutputStream(outputWriter, stop)
		stream.write(run(ctx, input, stream))
		stream.close()
	}()
	if err := writeStart(inputWriter); err != nil {
		t.Fatal(err)
	}

	encoder := json.NewEncoder(inputWriter)
	var messages []outputMessage
	decoder := json.NewDecoder(result)
	for {
		var message outputMessage
		if err := decoder.Decode(&message); err != nil {
			if !errors.Is(err, io.EOF) {
				t.Fatal(err)
			}
			break
		}
		messages = append(messages, message)
		next, closeInput := controls(message)
		for _, control := range next {
			var frame any = control
			if control.Operation == "steer_images" {
				frame = map[string]any{"op": control.Operation, "text": control.Text, "images": control.Images}
			}
			if err := encoder.Encode(frame); err != nil {
				t.Fatal(err)
			}
		}
		if closeInput {
			_ = inputWriter.Close()
		}
	}
	<-done
	return messages
}

func checkEvents(t *testing.T, messages []outputMessage, status string, types ...string) {
	t.Helper()
	var seen []string
	for _, message := range messages {
		seen = append(seen, message.Type)
	}
	if !slices.Equal(seen, types) || messages[len(messages)-1].Status != status {
		t.Fatalf("got %+v, want %v ending in %s", messages, types, status)
	}
}

// The protocol reader can publish completion before the control loop
// delivers its local receipt. Verify both, without imposing a race on them.
func checkApprovedTool(t *testing.T, messages []outputMessage, label string) []outputMessage {
	t.Helper()
	if len(messages) < 6 || messages[len(messages)-1].Type != "done" {
		t.Fatalf("missing tool activity: %+v", messages)
	}
	index := len(messages) - 2
	if messages[index].Type == "decision_received" {
		index--
	}
	if messages[index].Type != "tool" || messages[index].Text != label+" · Completed" {
		t.Fatalf("missing tool completion: %+v", messages)
	}
	return slices.Delete(slices.Clone(messages), index, index+1)
}

func TestToolProgressDoesNotAttachToAnotherTool(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "misdirected progress", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "unknown", "thread", "tool", "done")
	if messages[1].Text != "Command execution · Requested" {
		t.Fatal("unrelated progress entered the transcript")
	}
}

func TestMCPStartupSummarizesOnlyMatchingServers(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv("AGENTS_CODEX_FIXTURE_MCP_STARTUP", "1")
	start := inputMessage{Version: 1, Operation: "start", Prompt: "server startup", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
	if messages[1].Text != "MCP startup · 1 ready · 1 starting" ||
		messages[2].Text != "MCP startup · 1 ready · 1 awaiting sign-in" ||
		messages[3].Text != "Assistant reply" {
		t.Fatal("expected a bounded startup snapshot and the final assistant reply")
	}
}

func TestAutoReviewsRemainObservations(t *testing.T) {
	for _, prompt := range []string{"auto reviews", "review swap", "review stale", "review conflict", "review source"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			if prompt == "review conflict" {
				checkEvents(t, messages, "unknown", "thread", "tool", "tool", "done")
				return
			}
			if prompt != "auto reviews" {
				checkEvents(t, messages, "unknown", "thread", "tool", "done")
				return
			}
			checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "tool", "tool", "tool", "delta", "done")
			for index, label := range []string{
				"Codex auto-review 1 · Command · In progress",
				"Codex auto-review 2 · Network access · In progress",
				"Codex auto-review 2 · Network access · Denied",
				"Codex auto-review 1 · Command · Approved",
				"Codex auto-review 3 · Command · Timed out",
				"Codex auto-review 4 · Command · Aborted",
				"Reply after reviews",
			} {
				if messages[index+1].Text != label {
					t.Fatalf("unexpected text at %d: %q", index, messages[index+1].Text)
				}
			}
		})
	}
}

func TestProviderWarningsAndErrorsKeepTheirScope(t *testing.T) {
	for _, prompt := range []string{"guardian notices", "invalid guardian", "invalid windows", "provider notices", "early notices", "wrong warning target", "invalid warning", "stale error", "sign-in notices"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			if prompt == "guardian notices" {
				t.Setenv("AGENTS_CODEX_FIXTURE_WINDOWS_WARNING", "1")
			}
			if prompt == "provider notices" {
				t.Setenv("AGENTS_CODEX_FIXTURE_GLOBAL_WARNING", "1")
			}
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			switch prompt {
			case "guardian notices":
				checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "delta", "done")
				if messages[1].Text != "Codex Windows warning · Check write permissions" ||
					messages[2].Text != "Codex Guardian warning · Details kept private" ||
					messages[3].Text != "Codex thread warning · Details kept private" ||
					messages[4].Text != "Recovered reply" {
					t.Fatal("expected separate scoped warnings and the final reply")
				}
			case "invalid guardian", "invalid windows", "invalid warning", "stale error":
				checkEvents(t, messages, "unknown", "thread", "done")
			case "sign-in notices":
				checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "delta", "done")
				if messages[1].Text != "Response stream disconnected · Codex will retry" ||
					messages[2].Text != "Authorization failed · Check codex login status · Codex will retry" ||
					messages[3].Text != "Authorization failed · Check codex login status" ||
					messages[4].Text != "Recovered reply" {
					t.Fatalf("unexpected sign-in guidance or reply: %+v", messages)
				}
			case "early notices":
				checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
				if messages[1].Text != "Codex thread warning · Details kept private" ||
					messages[2].Text != "Context window exceeded" || messages[3].Text != "Recovered reply" {
					t.Fatal("early warnings must wait for acknowledgement and preserve the terminal result")
				}
			case "wrong warning target":
				checkEvents(t, messages, "success", "thread", "delta", "done")
			default:
				checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "tool", "delta", "done")
				if messages[1].Text != "Codex session warning · Details kept private" ||
					messages[2].Text != "Codex thread warning · Details kept private" ||
					messages[3].Text != "Server overloaded · Codex will retry" ||
					messages[4].Text != "Server overloaded" ||
					messages[5].Text != "Recovered reply" {
					t.Fatal("expected fixed warning labels and the final reply")
				}
			}
		})
	}
}

func TestConfigurationNoticesAreBoundedAndPrivate(t *testing.T) {
	for _, phase := range []string{"startup", "during turn", "malformed"} {
		t.Run(phase, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			t.Setenv("AGENTS_CODEX_FIXTURE_NOTICES", phase)
			start := inputMessage{Version: 1, Operation: "start", Prompt: "configuration notices", StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			if phase == "malformed" {
				checkEvents(t, messages, "unknown", "thread", "done")
				return
			}
			checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
			if messages[1].Text != "Codex configuration warning · Check local settings" ||
				messages[2].Text != "Codex deprecation notice · Check local settings" ||
				messages[3].Text != "Reply after notices" {
				t.Fatal("expected only the two fixed notices and the assistant reply")
			}
		})
	}
}

func TestCompletedPlanUsesOnlyFinalText(t *testing.T) {
	for _, prompt := range []string{
		"completed plan", "oversized plan", "invalid plan text", "blank plan", "failed plan", "misdirected plan", "empty plan delta",
	} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			switch prompt {
			case "misdirected plan":
				checkEvents(t, messages, "unknown", "thread", "done")
				return
			case "empty plan delta":
				checkEvents(t, messages, "success", "thread", "tool", "delta", "done")
				if !strings.HasPrefix(messages[1].Text, "Plan update\n") {
					t.Fatal("empty fragment should leave only the final preview")
				}
			default:
				checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
				if messages[1].Text != "Drafting plan" {
					t.Fatal("expected one fixed plan progress notice before completion")
				}
				expected := "Plan completed · Preview unavailable"
				if prompt == "completed plan" {
					expected = "Plan update\n- [pending] Inspect <sample>\nVerify"
				} else if prompt == "failed plan" {
					expected = "Plan failed"
				}
				if messages[2].Text != expected {
					t.Fatal("expected a single literal preview or the unavailable notice")
				}
			}
			if messages[len(messages)-2].Text != "Final answer" {
				t.Fatal("plan replaced the assistant answer")
			}
		})
	}
}

func TestReasoningProgressKeepsTextPrivate(t *testing.T) {
	for _, prompt := range []string{
		"reasoning content", "reasoning summary", "reasoning part",
		"misdirected reasoning", "stale reasoning", "invalid reasoning", "empty reasoning",
	} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			switch prompt {
			case "empty reasoning":
				checkEvents(t, messages, "success", "thread", "delta", "done")
			case "misdirected reasoning", "stale reasoning", "invalid reasoning":
				checkEvents(t, messages, "unknown", "thread", "done")
			default:
				checkEvents(t, messages, "success", "thread", "tool", "delta", "done")
				if messages[1].Text != "Reasoning in progress" || messages[2].Text != "Final answer" {
					t.Fatal("expected a single fixed label and the final answer")
				}
			}
		})
	}
}

func TestContextCompactionKeepsTheReplyAndSuppressesLegacyDuplicates(t *testing.T) {
	for _, prompt := range []string{"compaction", "legacy compaction", "unrelated compaction"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
				return nil, false
			})
			switch prompt {
			case "unrelated compaction":
				checkEvents(t, messages, "unknown", "thread", "done")
				return
			case "legacy compaction":
				checkEvents(t, messages, "success", "thread", "tool", "delta", "done")
			default:
				checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
				if messages[1].Text != "Compacting context" {
					t.Fatal("missing compaction start")
				}
			}
			if messages[len(messages)-3].Text != "Context compacted" || messages[len(messages)-2].Text != "Reply after compaction" {
				t.Fatal("expected one completion followed by the assistant reply")
			}
		})
	}
}

func TestHookProgressSurvivesEarlyDeliveryAndKeepsTheReply(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "hook progress", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "done")
	if messages[1].Text != "Hook · Prompt submission · Running" ||
		messages[2].Text != "Hook · Prompt submission · Failed" ||
		messages[3].Text != "Reply after hook" {
		t.Fatal("unexpected hook projection or missing reply")
	}
}

func TestGoalProgressShowsStatusOnlyAndCoalescesUpdates(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "goal progress", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "done")
	for i, want := range []string{"Provider goal · Active", "Provider goal · Paused", "Provider goal · Cleared"} {
		if messages[i+1].Text != want {
			t.Fatalf("goal label %d did not match %q", i, want)
		}
	}
}

func TestToolProgressIsBoundedAndIndependentOfTurnOutcome(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "tool progress", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "tool", "tool", "done")
	expected := []string{
		"MCP tool call · Requested",
		"MCP tool call · Progress reported",
		"MCP tool call · Failed",
		"File change · Requested",
		"File change · Completed",
	}
	for index, label := range expected {
		if messages[index+1].Text != label {
			t.Fatalf("tool event %d: got %q, want %q", index, messages[index+1].Text, label)
		}
	}
}

func TestDeclinedToolsDoNotEndTheTurn(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{
		Version:        1,
		Operation:      "start",
		Prompt:         "declined tools",
		StateDir:       state,
		TerminalOutput: true,
	}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})

	checkEvents(t, messages, "success", "thread", "tool", "terminal", "tool", "terminal", "tool", "tool", "done")
	expected := []string{
		"Command execution · Requested",
		"\n[Command started]\n",
		"Command execution · Declined",
		"\n[Command declined]\n",
		"File change · Requested",
		"File change · Declined",
	}
	for index, label := range expected {
		if messages[index+1].Text != label {
			t.Fatalf("event %d: got %q, want %q", index, messages[index+1].Text, label)
		}
	}
}

func TestRateLimitAlertIsCoalesced(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{
		Version: 1, Operation: "start", Prompt: "total only update",
		StateDir: state, ReadOnly: true, RateLimitAlert: true,
	}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "delta", "usage", "rate_limit_reached", "usage", "done")
	encoded, err := json.Marshal(messages[3])
	if err != nil || string(encoded) != `{"type":"rate_limit_reached"}` {
		t.Fatalf("unexpected alert payload %s", encoded)
	}
}

func TestTotalOnlyUpdateInvalidatesWorkerUsage(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "total only update", StateDir: state, ReadOnly: true}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "success", "thread", "delta", "usage", "usage", "done")
	if messages[2].RunTokens == nil || *messages[2].RunTokens != 130 {
		t.Fatal("missing initial worker count")
	}
	last := messages[3]
	if messages[2].ContextWindow == nil || *messages[2].ContextWindow != 128000 || last.ContextWindow != nil {
		t.Fatal("expected a context window only on the complete breakdown")
	}
	if last.RunTokens != nil || last.Input == nil || *last.Input != 11 || last.Output == nil || *last.Output != 2 {
		t.Fatal("expected last call counters without a confirmed worker count")
	}
}

func TestBridgeInvalidatesEarlierDiffWhenReplacementCannotBeShown(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "replace diff", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "tool", "tool", "delta", "done")
	for index, body := range []string{"+first", "", "", "", "+last"} {
		if messages[index+1].Text != "Diff update\n"+body {
			t.Fatalf("unexpected diff projection at position %d", index)
		}
	}
}

func TestBridgeStreamsAndResumesReadOnlyThread(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "stream and steer", StateDir: state, ReadOnly: true, Reasoning: "low"}
	steerOnDelta := func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "delta" {
			text := "Please inspect the interface."
			return &inputMessage{Operation: "steer", Text: &text}, false
		}
		return nil, false
	}
	first := scriptedTurn(t, start, steerOnDelta)
	checkEvents(t, first, "success", "thread", "tool", "tool", "delta", "usage", "done")
	if first[4].RunTokens == nil || *first[4].RunTokens != 130 {
		t.Fatal("fresh thread should report cumulative usage separately from the last model call")
	}
	wantPlan := "Plan update v1\n- [pending] Inspect workspace\nExplanation\nEarlier work:\n- [completed] Build"
	if first[4].CachedInput == nil || *first[4].CachedInput != 0 || first[4].ReasoningOutput == nil || *first[4].ReasoningOutput != 1 {
		t.Fatal("last model call usage details missing")
	}
	if first[0].Thread != "thread-fixture" || first[1].Text != wantPlan || first[2].Text != "Diff update\n+example" || first[3].Text != "draft" || *first[4].Input != 11 || *first[4].Output != 2 {
		t.Fatalf("unexpected streamed events: %+v", first)
	}

	canonicalWorkspace, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	path := claimPath(state, canonicalWorkspace, first[0].Thread)
	if err := os.Rename(path, path+".prepared"); err != nil {
		t.Fatal(err)
	}
	start.Thread = first[0].Thread
	start.Prompt = "resume with no deltas"
	start.Reasoning = "high"
	mismatch := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, mismatch, "failure", "done")
	if !strings.Contains(mismatch[0].Text, "did not send this request") || !strings.Contains(mismatch[0].Text, "new chat") {
		t.Fatalf("missing pre-dispatch recovery guidance: %q", mismatch[0].Text)
	}
	start.Reasoning = "low"
	t.Setenv("AGENTS_CODEX_FIXTURE_FAIL_RESUME", "on")
	failed := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, failed, "failure", "done")
	t.Setenv("AGENTS_CODEX_FIXTURE_FAIL_RESUME", "")
	second := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, second, "success", "thread", "delta", "usage", "done")
	if second[2].ContextWindow == nil || *second[2].ContextWindow != 128000 {
		t.Fatal("missing model context window on resumed call")
	}
	if second[2].RunTokens != nil {
		t.Fatal("resumed thread usage includes older turns")
	}
	if second[1].Text != "final answer" {
		t.Fatalf("completed text was not projected: %+v", second)
	}

	start.Prompt = "disconnect after ack"
	unknown := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, unknown, "unknown", "thread", "done")
	entries, err := os.ReadDir(filepath.Join(state, "attempts"))
	if err != nil || len(entries) != 0 {
		t.Fatalf("unreachable predecessor or disconnected attempt was retained: %v, %v", entries, err)
	}
}

func TestBridgeRestoresClaimAfterCancelledCommitWithNoWrite(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	request := inputMessage{Version: 1, Operation: "start", Prompt: "request approval", StateDir: state}
	first := scriptedTurn(t, request, func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "approval" {
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		}
		return nil, false
	})
	first = checkApprovedTool(t, first, "Command execution")
	checkEvents(t, first, "success", "thread", "tool", "approval", "decision_received", "done")

	workspace, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	request.Thread = first[0].Thread
	codex, err := codexExecutable()
	if err != nil {
		t.Fatal(err)
	}
	output := newOutputStream(io.Discard, nil)
	defer output.close()
	bridge, err := newAdapter(request, workspace, codex, output)
	if err != nil {
		t.Fatal(err)
	}
	prior := bridge.reservation.claim
	syncStarted := make(chan struct{})
	releaseSync := make(chan struct{})
	var unblock sync.Once
	defer unblock.Do(func() { close(releaseSync) })
	syncCount := 0
	bridge.reservation.syncDirectory = func(path string) error {
		syncCount++
		if syncCount == 2 {
			close(syncStarted)
			<-releaseSync
		}
		return appserversupervisor.SyncDirectory(path)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	setup := make(chan setupResult, 1)
	go func() { setup <- bridge.setup(ctx, turnPrompt{text: request.Prompt}) }()
	select {
	case <-syncStarted:
		cancel()
	case <-ctx.Done():
		t.Fatal("resume did not reach the blocked pre-write commit")
	}
	var active setupResult
	select {
	case active = <-setup:
		if !errors.Is(active.err, appserversupervisor.ErrClaimRejected) || active.attempted {
			t.Fatalf("transport did not report a confirmed no-write: %+v", active)
		}
	case <-time.After(time.Second):
		t.Fatal("setup waited for an uncancellable filesystem sync")
	}
	unblock.Do(func() { close(releaseSync) })
	if completed := bridge.finish(active, terminal("cancelled", ""), false); completed.Text != "" {
		t.Fatalf("successful no-write rollback was not confirmed: %+v", completed)
	}

	restored, err := reserveIdle(claimPath(state, workspace, request.Thread), "next", request)
	if err != nil {
		t.Fatal(err)
	}
	defer restored.finish(true)
	if restored.claim != prior {
		t.Fatalf("restored claim does not match the previous idle evidence: %+v", restored.claim)
	}
}

func TestLegacyFileOutputCannotAttachToAnotherTool(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "misdirected patch output", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "unknown", "thread", "tool", "done")
	if messages[1].Text != "Command execution · Requested" {
		t.Fatal("file output was attributed to the command")
	}
}

func revisedPatchFixture(prompt string) bool {
	switch prompt {
	case "revised patch", "unavailable patch", "conflicting patch":
		return true
	default:
		return false
	}
}

func TestBridgeReviewsOnlyTheLatestPatch(t *testing.T) {
	for _, prompt := range []string{"revised patch", "unavailable patch", "conflicting patch"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
				if message.Type == "approval" {
					allow := false
					return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
				}
				return nil, false
			})
			if prompt == "unavailable patch" || prompt == "conflicting patch" {
				checkEvents(t, messages, "failure", "thread", "tool", "tool", "done")
				if !strings.HasPrefix(messages[3].Text, "Agents automatically declined a workspace change") {
					t.Fatal("missing automatic workspace denial")
				}
			} else {
				if strings.Contains(messages[len(messages)-1].Text, "automatically") {
					t.Fatal("a user denial was attributed to the adapter")
				}
				checkEvents(t, messages, "failure", "thread", "tool", "tool", "approval", "decision_received", "done")
				request := messages[3]
				if request.ApprovalKind != "workspace_change" || !strings.HasSuffix(request.Text, "example.txt\n+latest\n") ||
					strings.Contains(request.Text, "+sample") || strings.Contains(request.Text, "+intermediate") {
					t.Fatal("expected only the last complete patch")
				}
			}
			if messages[2].Text != "File change · Patch updated" {
				t.Fatal("expected one fixed revision label")
			}
		})
	}
}

func TestBridgeClassifiesWorkspaceApprovalAndPreservesPatch(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "request patch", StateDir: state}
	messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "approval" {
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		}
		return nil, false
	})
	messages = checkApprovedTool(t, messages, "File change")
	checkEvents(t, messages, "success", "thread", "tool", "approval", "decision_received", "done")
	request := messages[2]
	if request.ApprovalKind != "workspace_change" || !request.DenialEndsTurn ||
		!strings.HasSuffix(request.Text, "example.txt\n+sample\n") || request.ID != messages[3].ID {
		t.Fatal("expected a correlated workspace change with complete patch")
	}
}

func TestBridgeForwardsApprovalAndCancelsOnEOF(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "request approval", StateDir: state}
	approval := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "approval" {
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		}
		return nil, false
	})
	approval = checkApprovedTool(t, approval, "Command execution")
	checkEvents(t, approval, "success", "thread", "tool", "approval", "decision_received", "done")
	if approval[3].ID != approval[2].ID || approval[4].Text != "" {
		t.Fatalf("approval receipt or idle continuation was lost: %+v", approval)
	}
	if approval[2].ApprovalKind != "command_execution" || !approval[2].DenialEndsTurn {
		t.Fatal("missing native command classification")
	}
	if !strings.HasSuffix(approval[2].Text, "\n\npwd") {
		t.Fatalf("approval did not include the exact command: %+v", approval[2])
	}

	start.Prompt = "wait for cancel"
	cancelled := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		return nil, message.Type == "delta"
	})
	checkEvents(t, cancelled, "cancelled", "thread", "delta", "done")
}

func TestBridgeAnswersApprovalBeforeSteerReply(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "approval before steer reply", StateDir: state}
	messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		switch message.Type {
		case "delta":
			text := "Review the command first."
			return &inputMessage{Operation: "steer", Text: &text}, false
		case "approval":
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		default:
			return nil, false
		}
	})
	messages = checkApprovedTool(t, messages, "Command execution")
	checkEvents(t, messages, "success", "thread", "delta", "tool", "approval", "decision_received", "done")
	if messages[4].ID != messages[3].ID {
		t.Fatalf("decision receipt addressed the wrong request: %+v", messages[4])
	}
}

func TestBridgeCancelsAnIncompleteInitialFrame(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	output := newOutputStream(io.Discard, nil)
	defer output.close()
	result := make(chan outputMessage, 1)
	go func() { result <- run(ctx, reader, output) }()
	// A structurally incomplete frame keeps the reader blocked while stdin
	// stays open, just as it can during termination of the standalone CLI.
	if _, err := io.WriteString(writer, `{"op":`); err != nil {
		t.Fatal(err)
	}
	cancel()
	select {
	case terminal := <-result:
		if terminal.Type != "done" || terminal.Status != "cancelled" {
			t.Fatalf("incomplete frame cancellation = %+v", terminal)
		}
	case <-time.After(time.Second):
		t.Fatal("cancellation could not stop an incomplete frame")
	}
}

func TestModelNoticesKeepTheTurnBoundToItsOriginalModel(t *testing.T) {
	for _, prompt := range []string{
		"model notices", "model reroute", "early reroute", "model metadata reroute", "stale buffering",
		"foreign verification", "invalid verification", "invalid buffering",
	} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
			messages := scriptedTurn(t, start, noControl)
			switch prompt {
			case "model notices":
				checkEvents(t, messages, "success", "thread", "tool", "tool", "tool", "delta", "done")
				if messages[1].Text != "Codex is buffering the response" ||
					messages[2].Text != "Codex model verification notice" ||
					messages[3].Text != "Codex buffering indicator cleared" ||
					messages[4].Text != "Original reply" {
					t.Fatal("expected three fixed labels and the final reply")
				}
			case "model reroute", "early reroute", "model metadata reroute":
				checkEvents(t, messages, "unknown", "thread", "done")
				if messages[1].Text != "Codex reported a model routing change. The turn outcome is unknown. Check the original thread and workspace before retrying." {
					t.Fatalf("unexpected model guidance %q", messages[1].Text)
				}
				start.Thread = messages[0].Thread
				start.Prompt = "resume with no deltas"
				checkEvents(t, scriptedTurn(t, start, noControl), "failure", "done")
			default:
				checkEvents(t, messages, "unknown", "thread", "done")
			}
		})
	}
}

func TestBridgeReportsAccountNoticesWithoutResume(t *testing.T) {
	for _, prompt := range []string{"account update", "login completed", "login failed"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
			messages := scriptedTurn(t, start, noControl)
			checkEvents(t, messages, "unknown", "thread", "done")
			if messages[1].Text != "Codex sent an account notice. The turn outcome is unknown. Check Provider catalog → Account and the original thread before retrying." {
				t.Fatalf("unexpected account guidance %q", messages[1].Text)
			}
			start.Thread = messages[0].Thread
			start.Prompt = "resume with no deltas"
			checkEvents(t, scriptedTurn(t, start, noControl), "failure", "done")
		})
	}
}

func TestBridgeReportsActiveThreadLossWithoutResume(t *testing.T) {
	for _, test := range []struct {
		prompt  string
		message string
	}{
		{"native delegation", "Codex reported native subagent activity."},
		{"native completion", "Codex reported native subagent activity."},
		{"foreign delegation", "Codex disconnected before confirming the turn outcome."},
		{"stale delegation", "Codex disconnected before confirming the turn outcome."},
		{"thread closed", "Codex reported that this thread closed."},
		{"thread deleted", "Codex reported that this thread was deleted."},
		{"foreign thread deleted", "Codex disconnected before confirming the turn outcome."},
		{"malformed thread closed", "Codex disconnected before confirming the turn outcome."},
	} {
		t.Run(test.prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			start := inputMessage{Version: 1, Operation: "start", Prompt: test.prompt, StateDir: state}
			noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
			messages := scriptedTurn(t, start, noControl)
			checkEvents(t, messages, "unknown", "thread", "done")
			if !strings.HasPrefix(messages[1].Text, test.message) || strings.Contains(messages[1].Text, "private") {
				t.Fatalf("unexpected disconnect message %q", messages[1].Text)
			}
			start.Thread = messages[0].Thread
			start.Prompt = "resume with no deltas"
			checkEvents(t, scriptedTurn(t, start, noControl), "failure", "done")
		})
	}
}

func TestBridgeDoesNotResumeAnUnknownTurn(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "disconnect", StateDir: state}
	noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
	unknown := scriptedTurn(t, start, noControl)
	checkEvents(t, unknown, "unknown", "thread", "done")
	start.Thread = unknown[0].Thread
	start.Prompt = "resume with no deltas"
	checkEvents(t, scriptedTurn(t, start, noControl), "failure", "done")
}

func TestBridgeInterruptsAfterApprovalResolution(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "request approval then interrupt", StateDir: state}
	messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		if message.Type == "approval" {
			allow := true
			return &inputMessage{Operation: "decision", ID: message.ID, Allow: &allow}, false
		}
		if message.Type == "decision_received" {
			return &inputMessage{Operation: "cancel"}, false
		}
		return nil, false
	})
	checkEvents(t, messages, "cancelled", "thread", "tool", "approval", "decision_received", "done")
}

func TestBridgeExplainsAutomaticPermissionDenial(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "permission request", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, messages, "failure", "thread", "done")
	want := "Agents automatically declined a request for additional permissions. No permissions were granted."
	if !strings.HasPrefix(messages[1].Text, want) || strings.Contains(messages[1].Text, "private") {
		t.Fatal("expected a fixed permission denial without provider details")
	}
}

func TestAutomaticDenialNeedsConfirmedOutcome(t *testing.T) {
	for _, test := range []struct {
		reason    appserversupervisor.DisconnectReason
		cancelled bool
	}{
		{appserversupervisor.DisconnectTransportClosed, false},
		{appserversupervisor.DisconnectApprovalDenied, true},
	} {
		result := disconnectedTurn(string(test.reason), test.cancelled, providersession.ApprovalReasonPermission)
		if result.Status != "unknown" || strings.Contains(result.Text, "declined") {
			t.Fatal("unconfirmed decision reported as a denial")
		}
	}
}

func TestBridgeDeclinesRestrictedCommandWithoutPromptingForApproval(t *testing.T) {
	_, state := fakeEnvironment(t)
	start := inputMessage{Version: 1, Operation: "start", Prompt: "restricted approval", StateDir: state}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "thread", "tool", "done")
	if !strings.HasPrefix(messages[2].Text, "Agents automatically declined a command") {
		t.Fatal("expected a command denial without a user decision")
	}
}

func TestBridgeOutputStallCancelsTheOwner(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stream := newOutputStream(writer, cancel)
	stream.write(outputMessage{Type: "approval", ID: "decision", Text: "blocked pipe"})
	select {
	case <-ctx.Done():
	case <-time.After(outputWriteDeadline + time.Second):
		t.Fatal("blocked stdout did not cancel the owner")
	}
	_ = reader.Close()
	if stream.close() {
		t.Fatal("a stdout stall was reported as a completed drain")
	}
}

func TestBridgeFlushesTerminalFrameWhileReaderMakesProgress(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	stream := newOutputStream(writer, nil)
	stream.write(outputMessage{Type: "delta", Text: "answer"})
	stream.write(terminal("success", ""))
	flushed := make(chan bool, 1)
	go func() { flushed <- stream.close() }()

	scanner := bufio.NewScanner(reader)
	for _, want := range []string{"delta", "done"} {
		// Each individual frame completes within its write deadline, but
		// the combined drain takes longer than a single deadline.
		time.Sleep(outputWriteDeadline * 3 / 5)
		select {
		case <-flushed:
			t.Fatal("flush exited before a progressing reader reached the terminal frame")
		default:
		}
		if !scanner.Scan() {
			t.Fatal("expected output frame")
		}
		var message outputMessage
		if err := json.Unmarshal(scanner.Bytes(), &message); err != nil || message.Type != want {
			t.Fatalf("frame = %+v, err = %v", message, err)
		}
	}
	select {
	case ok := <-flushed:
		if !ok {
			t.Fatal("a progressing reader was reported as stalled")
		}
	case <-time.After(outputWriteDeadline):
		t.Fatal("flush did not finish after the terminal frame")
	}
}

type observedWriter struct {
	io.Writer
	start chan struct{}
}

func (writer observedWriter) Write(data []byte) (int, error) {
	select {
	case writer.start <- struct{}{}:
	default:
	}
	return writer.Writer.Write(data)
}

func TestBridgeBackpressuresABurstUntilOutputCanDeliverTerminal(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	started := make(chan struct{}, 1)
	stream := newOutputStream(observedWriter{Writer: writer, start: started}, nil)
	stream.write(outputMessage{Type: "delta", Text: "first"})
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("writer did not begin")
	}
	for i := 0; i < maxOutputQueue; i++ {
		stream.write(outputMessage{Type: "delta", Text: "queued"})
	}
	flushed := make(chan struct{})
	go func() {
		defer close(flushed)
		stream.write(terminal("success", ""))
		stream.close()
		_ = writer.Close()
	}()
	scanner := bufio.NewScanner(reader)
	var messages []outputMessage
	for scanner.Scan() {
		var message outputMessage
		if err := json.Unmarshal(scanner.Bytes(), &message); err != nil {
			t.Fatal(err)
		}
		messages = append(messages, message)
	}
	<-flushed
	if len(messages) != maxOutputQueue+2 || messages[len(messages)-1].Type != "done" {
		t.Fatalf("queue burst lost output: received %d messages", len(messages))
	}
}

const fixtureUnansweredStart = "hold turn start until EOF"
const fixtureLateInterrupt = "acknowledge interrupt then delay terminal confirmation"
const fixtureUnansweredInterrupt = "return delayed start then ignore interrupt"
const fixtureStartStopPrompt = "respond to turn start after Stop"
const fixtureSteerStopPrompt = "respond to steer after Stop"

func TestBridgeInterruptsAfterInFlightSteerReplies(t *testing.T) {
	checkStopDuringDispatch(t, fixtureSteerStopPrompt, true)
}

func TestBridgeInterruptsAfterInFlightStartReplies(t *testing.T) {
	checkStopDuringDispatch(t, fixtureStartStopPrompt, true)
}

func TestBridgeBoundsStopAcrossDelayedStartAndUnansweredInterrupt(t *testing.T) {
	checkStopDuringDispatch(t, fixtureUnansweredInterrupt, true)
}

func TestBridgeBoundsStopDuringUnansweredStart(t *testing.T) {
	checkStopDuringDispatch(t, fixtureUnansweredStart, false)
}

func checkStopDuringDispatch(t *testing.T, prompt string, release bool) {
	workspace, state := fakeEnvironment(t)
	workspace, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(t.TempDir(), "steer-started")
	t.Setenv("AGENTS_CODEX_FIXTURE_STEER_MARKER", marker)
	codex, err := codexExecutable()
	if err != nil {
		t.Fatal(err)
	}
	output := newOutputStream(io.Discard, nil)
	defer output.close()
	bridge, err := newAdapter(inputMessage{StateDir: state}, workspace, codex, output)
	if err != nil {
		t.Fatal(err)
	}

	ctx, stop := context.WithTimeout(context.Background(), 8*time.Second)
	defer stop()
	controls := make(chan inputMessage)
	result := make(chan outputMessage, 1)
	go func() {
		result <- bridge.run(ctx, ctx, turnPrompt{text: prompt}, controls)
	}()
	sendControl := func(control inputMessage) {
		t.Helper()
		select {
		case controls <- control:
		case message := <-result:
			t.Fatalf("bridge finished before the native operation could reply: %+v", message)
		case <-ctx.Done():
			t.Fatal("bridge did not receive the control")
		}
	}
	if prompt == fixtureSteerStopPrompt {
		text := "Clarify the pending step."
		sendControl(inputMessage{Operation: "steer", Text: &text})
	}
	if err := waitForFixtureMarker(marker); err != nil {
		t.Fatal("fixture did not receive the operation")
	}
	stoppedAt := time.Now()
	sendControl(inputMessage{Operation: "cancel"})
	// The unbuffered duplicate Stop proves the loop has handled the first
	// Stop while the fake Codex is still holding its response.
	sendControl(inputMessage{Operation: "cancel"})
	if !release {
		select {
		case message := <-result:
			if message.Status != "unknown" || message.Text != "The turn outcome could not be confirmed." {
				t.Fatalf("expected unconfirmed start: %+v", message)
			}
		case <-ctx.Done():
			t.Fatal("Stop exceeded the startup and shutdown budgets")
		}
		return
	}
	// Hold the native response beyond both former short grace periods.
	// An exact interruption must still follow the committed operation.
	time.Sleep(1250 * time.Millisecond)
	if err := os.WriteFile(marker+".release", nil, 0o600); err != nil {
		t.Fatal(err)
	}

	select {
	case message := <-result:
		if prompt == fixtureUnansweredInterrupt {
			if message.Status != "unknown" || !strings.Contains(message.Text, "Stop deadline") {
				t.Fatalf("unanswered interrupt had an unexpected result: %+v", message)
			}
			if time.Since(stoppedAt) > hostStopDeadline+250*time.Millisecond {
				t.Fatal("interrupt received a fresh timeout after setup")
			}
		} else if message.Status != "cancelled" {
			t.Fatalf("the native interruption was not confirmed: %+v", message)
		}
	case <-ctx.Done():
		t.Fatal("bridge did not complete the cancellation")
	}
	if _, err := os.Stat(marker + ".interrupt"); err != nil {
		t.Fatalf("native Codex did not receive the exact interrupt: %v", err)
	}
}

func TestBridgeCancelsWithoutWaitingForSteerReply(t *testing.T) {
	checkUnansweredSteer(t, "hold steer", "cancelled")
}

func TestBridgeWaitsForTerminalAfterInterruptReceipt(t *testing.T) {
	checkUnansweredSteer(t, fixtureLateInterrupt, "cancelled")
}

func TestBridgeDoesNotInferCancellationWithoutInterruptConfirmation(t *testing.T) {
	checkUnansweredSteer(t, "hold steer and interrupt", "unknown")
}

func checkUnansweredSteer(t *testing.T, prompt, expectedStatus string) {
	t.Helper()
	text := "Wait for confirmation."
	checkPendingSteer(t, prompt, expectedStatus, inputMessage{Operation: "steer", Text: &text})
}

func checkPendingSteer(t *testing.T, prompt, expectedStatus string, control any) {
	t.Helper()
	_, state := fakeEnvironment(t)
	marker := filepath.Join(t.TempDir(), "steer-started")
	t.Setenv("AGENTS_CODEX_FIXTURE_STEER_MARKER", marker)
	input, writer := io.Pipe()
	defer input.Close()
	defer writer.Close()
	result := make(chan outputMessage, 1)
	go func() {
		output := newOutputStream(io.Discard, nil)
		defer output.close()
		result <- run(context.Background(), input, output)
	}()
	encoder := json.NewEncoder(writer)
	if err := encoder.Encode(inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}); err != nil {
		t.Fatal(err)
	}
	if err := encoder.Encode(control); err != nil {
		t.Fatal(err)
	}
	if err := waitForFixtureMarker(marker); err != nil {
		t.Fatal("fixture did not reach the steering request")
	}
	if err := encoder.Encode(inputMessage{Operation: "cancel"}); err != nil {
		t.Fatal(err)
	}
	select {
	case message := <-result:
		if message.Status != expectedStatus {
			t.Fatalf("expected %s while steer was pending: %+v", expectedStatus, message)
		}
		if prompt == "hold steer and interrupt" {
			if _, err := os.Stat(marker + ".eof"); err != nil {
				t.Fatalf("fixture did not receive stdin EOF: %v", err)
			}
			if message.unconfirmedShutdown {
				t.Fatal("child ignoring EOF was not reaped before Stop returned")
			}
		}
		if _, err := os.Stat(marker + ".interrupt"); err != nil {
			t.Fatalf("missing exact interrupt before steer reply: %v", err)
		}
	case <-time.After(hostStopDeadline + 250*time.Millisecond):
		t.Fatal("cancellation exceeded the host Stop deadline")
	}
}

func waitForFixtureMarker(path string) error {
	deadline := time.NewTimer(3 * time.Second)
	defer deadline.Stop()
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	for {
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			return err
		}
		select {
		case <-ticker.C:
		case <-deadline.C:
			return errors.New("fixture marker was not created")
		}
	}
}

func TestReadOnlyBridgeIdentifiesIncompatibleCLI(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv("AGENTS_CODEX_FIXTURE_VERSION", "0.143.0")
	start := inputMessage{Version: 1, Operation: "start", Prompt: "inspect files", StateDir: state, ReadOnly: true}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "done")
	if !strings.Contains(messages[0].Text, "requires Codex CLI 0.144.1") {
		t.Fatalf("missing read-only version guidance: %q", messages[0].Text)
	}
}

func TestReadOnlyBridgeRejectsInheritedMCP(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv("AGENTS_CODEX_FIXTURE_MCP", "enabled")
	start := inputMessage{Version: 1, Operation: "start", Prompt: "inspect files", StateDir: state, ReadOnly: true}
	messages := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "failure", "done")
	if strings.Contains(messages[0].Text, "requires Codex CLI") {
		t.Fatal("a configuration failure was reported as a version mismatch")
	}
}

type fakeRequest struct {
	ID     uint64          `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
	Result json.RawMessage `json:"result"`
}

type fakeEnvelope struct {
	ID     *uint64 `json:"id,omitempty"`
	Method string  `json:"method,omitempty"`
	Params any     `json:"params,omitempty"`
	Result any     `json:"result,omitempty"`
}

func runFakeCodex() error {
	var request fakeRequest
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	response := func(result any) { _ = encoder.Encode(fakeEnvelope{ID: &request.ID, Result: result}) }
	notice := func(method string, params any) { _ = encoder.Encode(fakeEnvelope{Method: method, Params: params}) }
	const turnID, itemID = "turn-fixture", "item-fixture"
	configurationNotices := func() {
		notice("configWarning", map[string]any{
			"summary": "private summary", "details": "private details", "path": "/private/config.toml",
			"range": nil,
		})
		notice("deprecationNotice", map[string]string{"summary": "private setting", "details": "private guidance"})
	}
	var quotaEnabled bool
	threadID := "thread-fixture"
	terminalNotice := func(status string) {
		notice("turn/completed", map[string]any{"threadId": threadID, "turn": map[string]string{"id": turnID, "status": status}})
		notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "idle"}})
	}
	itemNotice := func(method, itemType, status, text string) {
		notice(method, map[string]any{"threadId": threadID, "turnId": turnID, "item": map[string]string{"id": itemID, "type": itemType, "status": status, "text": text}})
	}
	for _, flag := range []string{"features.multi_agent=false", "features.multi_agent_v2=false"} {
		if !slices.Contains(os.Args, flag) {
			return errors.New("missing native delegation restriction")
		}
	}
	readOnly := slices.Contains(os.Args, `sandbox_mode="read-only"`)
	if readOnly {
		for _, override := range []string{`approval_policy="never"`, `mcp_servers={}`, `plugins={}`, `features.apps=false`, `features.hooks=false`, `features.goals=false`, `web_search="disabled"`} {
			if !slices.Contains(os.Args, override) {
				return errors.New("read-only startup override was missing")
			}
		}
	}
	prompt := ""
	var questionReplyID uint64
	var waitingSteerReply *uint64
	workspace := ""
	resumed := false
	for {
		request = fakeRequest{}
		if err := decoder.Decode(&request); err != nil {
			if errors.Is(err, io.EOF) {
				if prompt == "hold steer and interrupt" {
					marker := os.Getenv("AGENTS_CODEX_FIXTURE_STEER_MARKER")
					if err := os.WriteFile(marker+".eof", nil, 0o600); err != nil {
						return err
					}
					time.Sleep(12 * time.Second)
				}
				return nil
			}
			return err
		}
		switch request.Method {
		case "initialize":
			var settings struct {
				Capabilities struct {
					OptOut []string `json:"optOutNotificationMethods"`
				} `json:"capabilities"`
			}
			if err := json.Unmarshal(request.Params, &settings); err != nil {
				return err
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_GLOBAL_WARNING") != "" && slices.Contains(settings.Capabilities.OptOut, "warning") {
				return errors.New("chat did not subscribe to warnings")
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_MCP_STARTUP") != "" && slices.Contains(settings.Capabilities.OptOut, "mcpServer/startupStatus/updated") {
				return errors.New("missing MCP startup subscription")
			}
			quotaEnabled = !slices.Contains(settings.Capabilities.OptOut, "account/rateLimits/updated")
			version := os.Getenv("AGENTS_CODEX_FIXTURE_VERSION")
			if version == "" {
				version = "0.144.1"
			}
			response(map[string]string{"userAgent": "codex/" + version, "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"})
		case "initialized":
			if os.Getenv("AGENTS_CODEX_FIXTURE_WINDOWS_WARNING") != "" {
				notice("windows/worldWritableWarning", map[string]any{
					"extraCount": 2, "failedScan": false, "samplePaths": []string{"private path"},
				})
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_GLOBAL_WARNING") != "" {
				notice("warning", map[string]any{"threadId": nil, "message": "private startup"})
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_NOTICES") == "startup" {
				configurationNotices()
			}
		case "config/read":
			features := make(map[string]bool)
			for _, name := range []string{"apps", "goals", "hooks", "in_app_browser", "memories", "multi_agent", "multi_agent_v2", "plugins", "remote_plugin", "skill_env_var_dependency_prompt", "skill_mcp_dependency_install"} {
				features[name] = false
			}
			config := map[string]any{"approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled", "features": features}
			if os.Getenv(fixtureForkMode) == "detached" {
				settings := map[string]string{
					"model":                  appserversupervisor.PinnedModel,
					"review_model":           appserversupervisor.PinnedModel,
					"model_provider":         "openai",
					"model_reasoning_effort": "low",
				}
				for name, value := range settings {
					if slices.Contains(os.Args, name+"=\""+value+"\"") {
						config[name] = value
					}
				}
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_MCP") != "" {
				config["mcp_servers"] = map[string]any{"enabled-fixture": map[string]bool{"enabled": true}}
			}
			response(map[string]any{"config": config})
		case "model/list":
			model := map[string]any{"id": appserversupervisor.PinnedModel, "supportedReasoningEfforts": []map[string]string{{"reasoningEffort": appserversupervisor.PinnedReasoningEffort}, {"reasoningEffort": "low"}}}
			if modalities := os.Getenv(fixtureImageModalities); modalities != "" {
				model["inputModalities"] = strings.Split(modalities, ",")
			}
			response(map[string]any{"data": []any{model}})
		case "thread/list", "thread/read":
			value, err := fixtureForkParent(request)
			if err != nil {
				return err
			}
			response(value)
		case "thread/start", "thread/resume", "thread/fork":
			resumed = request.Method == "thread/resume"
			forked := request.Method == "thread/fork"
			if marker := os.Getenv(fixtureImageThreadMarker); !resumed && marker != "" {
				if err := os.WriteFile(marker, nil, 0o600); err != nil {
					return err
				}
			}
			if resumed && os.Getenv("AGENTS_CODEX_FIXTURE_FAIL_RESUME") != "" {
				return errors.New("simulated pre-dispatch resume failure")
			}
			var params struct {
				ThreadID string `json:"threadId"`
				Cwd      string `json:"cwd"`
				Sandbox  string `json:"sandbox"`
				Approval string `json:"approvalPolicy"`
				Reviewer string `json:"approvalsReviewer"`
				Model    string `json:"model"`
				Provider string `json:"modelProvider"`
			}
			if resumed && os.Getenv(fixtureForkMode) != "" {
				if json.Unmarshal(request.Params, &params) != nil {
					return errors.New("invalid child resume")
				}
				threadID = params.ThreadID
			}
			if json.Unmarshal(request.Params, &params) != nil || (resumed && params.ThreadID != threadID) {
				return errors.New("incorrect thread correlation")
			}
			if forked {
				if err := fixtureForkRequest(request); err != nil {
					return err
				}
				threadID = "thread-child"
				if os.Getenv(fixtureForkMode) == "same-child" {
					threadID = params.ThreadID
				}
			}
			if readOnly && (params.Sandbox != "read-only" || params.Approval != "never") {
				return errors.New("incorrect read-only thread policy")
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_REVIEW") != "" {
				var settings struct {
					Config struct {
						ReviewModel string `json:"review_model"`
						Effort      string `json:"model_reasoning_effort"`
					} `json:"config"`
				}
				if json.Unmarshal(request.Params, &settings) != nil || settings.Config.ReviewModel != params.Model || settings.Config.Effort != "low" {
					return errors.New("review thread did not pin the selected model and effort")
				}
			}
			workspace = params.Cwd
			sandbox := map[string]any{"type": "readOnly", "networkAccess": false}
			if !readOnly {
				sandbox = map[string]any{"type": "workspaceWrite", "writableRoots": []string{params.Cwd}, "networkAccess": false, "excludeSlashTmp": true, "excludeTmpdirEnvVar": true}
			}
			status := map[string]any{"type": "idle"}
			if resumed && os.Getenv(fixtureResumeActive) != "" {
				status = map[string]any{"type": "active", "activeFlags": []string{}}
			}
			thread := map[string]any{"id": threadID, "cwd": params.Cwd, "status": status}
			restoreUsage := resumed && os.Getenv("AGENTS_CODEX_FIXTURE_COMPACTED") == "interrupted"
			if restoreUsage {
				thread["turns"] = []map[string]string{
					{"id": "original", "status": "completed"},
					{"id": "stopped", "status": "interrupted"},
				}
			}
			restoreEstimate := resumed && os.Getenv("AGENTS_CODEX_FIXTURE_COMPACTED") == "1"
			if restoreEstimate {
				thread["turns"] = []map[string]any{{
					"id": "previous-compact", "status": "completed",
					"items": []map[string]string{{"id": "previous-item", "type": "contextCompaction"}},
				}}
			}
			if forked {
				thread["forkedFromId"] = params.ThreadID
				thread["ephemeral"] = false
				thread["turns"] = []map[string]string{
					{"id": "parent-turn", "status": "completed"},
					{"id": "aborted", "status": "interrupted"},
				}
			}
			response(map[string]any{"thread": thread, "cwd": params.Cwd, "approvalPolicy": params.Approval, "approvalsReviewer": params.Reviewer, "sandbox": sandbox, "model": params.Model, "modelProvider": params.Provider})
			if restoreUsage {
				noticeUsage(notice, threadID, "original")
			}
			if restoreEstimate {
				notice("thread/tokenUsage/updated", fixtureCompactionEstimate(threadID, "previous-compact"))
			}
			if os.Getenv("AGENTS_CODEX_FIXTURE_MCP_STARTUP") != "" {
				for _, name := range []string{"private-a", "private-b"} {
					notice("mcpServer/startupStatus/updated", map[string]string{
						"name": name, "threadId": threadID, "status": "starting",
					})
				}
				notice("mcpServer/startupStatus/updated", map[string]string{
					"name": "private-other", "threadId": "unrelated", "status": "failed",
				})
			}
			if forked {
				noticeUsage(notice, threadID, "parent-turn")
			}
		case "skills/list":
			choices, err := fixtureSkillReply(request)
			if err != nil {
				return err
			}
			response(choices)
		case "thread/compact/start":
			var params map[string]string
			if !resumed || json.Unmarshal(request.Params, &params) != nil || len(params) != 1 || params["threadId"] != threadID {
				return errors.New("compaction requires an exact resumed thread")
			}
			response(map[string]any{})
			notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "active"}})
			notice("turn/started", map[string]any{
				"threadId": threadID, "turn": map[string]string{"id": turnID, "status": "inProgress"},
			})
			item := map[string]any{
				"threadId": threadID, "turnId": turnID,
				"item": map[string]string{"id": itemID, "type": "contextCompaction"},
			}
			notice("item/started", item)
			notice("thread/tokenUsage/updated", fixtureCompactionEstimate(threadID, turnID))
			notice("item/completed", item)
			terminalNotice("completed")
		case "review/start":
			if !readOnly {
				return errors.New("review needs read-only policy")
			}
			if os.Getenv(fixtureForkMode) == "detached" {
				if !resumed || threadID != "thread-fixture" {
					return errors.New("detached review requires the resumed parent")
				}
				threadID = "thread-child"
			}
			if err := fixtureReview(request, threadID, turnID, response, notice); err != nil {
				return err
			}
			terminalNotice("completed")
		case "turn/start":
			if marker := os.Getenv(fixtureResumePromptMarker); resumed && marker != "" {
				if err := os.WriteFile(marker, nil, 0o600); err != nil {
					return err
				}
			}
			var params struct {
				Input   []fixtureTurnInput `json:"input"`
				Sandbox struct {
					Type    string `json:"type"`
					Network bool   `json:"networkAccess"`
				} `json:"sandboxPolicy"`
				Approval string `json:"approvalPolicy"`
				Effort   string `json:"effort"`
			}
			if json.Unmarshal(request.Params, &params) != nil || len(params.Input) == 0 || params.Sandbox.Network {
				return errors.New("invalid turn policy")
			}
			if readOnly && (params.Sandbox.Type != "readOnly" || params.Approval != "never") {
				return errors.New("incorrect read-only turn policy")
			}
			prompt = params.Input[0].Text
			// A writable Agents turn can append the optional worker instructions.
			if original, _, found := strings.Cut(prompt, "\n\n[Agents] Optional:"); found {
				switch original {
				case "thread closed", "thread deleted", "foreign thread deleted", "malformed thread closed",
					"account update", "login completed", "login failed", "auto reviews", "guardian notices",
					"model notices", "model reroute":
					prompt = original
				}
			}
			if strings.HasPrefix(prompt, "permission request\n\n[Agents] Optional:") {
				prompt = "permission request"
			}
			if strings.HasPrefix(prompt, "revised patch\n\n[Agents] Optional:") {
				prompt = "revised patch"
			}
			if strings.HasPrefix(prompt, fixtureQuestionForm+"\n\n[Agents] Optional:") {
				prompt = fixtureQuestionForm
			}
			if prompt == fixtureFilePrompt || prompt == fixtureFilesPrompt {
				if err := verifyFileSpan(request.Params, prompt); err != nil {
					return err
				}
			} else if prompt == fixtureSkillPrompt {
				want := fixtureTurnInput{Type: "skill", Name: fixtureSkillName, Path: fixtureSkillPath(workspace)}
				if len(params.Input) != 2 || params.Input[0] != (fixtureTurnInput{Type: "text", Text: prompt}) || params.Input[1] != want {
					return errors.New("native skill item did not match the selected entry")
				}
			} else if prompt == fixtureImagePrompt {
				if err := verifyFixtureImageInput(params.Input); err != nil {
					return err
				}
				item := map[string]any{"type": "userMessage", "id": "image-user-fixture", "content": params.Input}
				fields := map[string]any{"threadId": threadID, "turnId": turnID, "item": item}
				notice("item/started", fields)
				notice("item/completed", fields)
			} else if len(params.Input) != 1 || params.Input[0].Type != "text" || params.Input[0].URL != "" {
				return errors.New("unexpected image input")
			}
			if (prompt == "stream and steer" || prompt == "resume with no deltas") && params.Effort != "low" {
				return errors.New("unsupported or unretained reasoning selection")
			}
			if prompt == "resume with no deltas" && !resumed {
				return errors.New("turn was not resumed")
			}
			if prompt == fixtureStartStopPrompt || prompt == fixtureUnansweredStart || prompt == fixtureUnansweredInterrupt {
				marker := os.Getenv("AGENTS_CODEX_FIXTURE_STEER_MARKER")
				if err := os.WriteFile(marker, nil, 0o600); err != nil {
					return err
				}
				if prompt == fixtureUnansweredStart {
					continue
				}
				if err := waitForFixtureMarker(marker + ".release"); err != nil {
					return err
				}
			}
			if prompt == "disconnect" {
				return nil
			}
			if prompt == "early reroute" {
				notice("model/rerouted", map[string]string{
					"threadId": threadID, "turnId": turnID, "fromModel": appserversupervisor.PinnedModel,
					"toModel": "private-model", "reason": "highRiskCyberActivity",
				})
				continue
			}
			buffering := func(show bool) {
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "showBufferingUi": show,
					"model": appserversupervisor.PinnedModel, "fasterModel": "private-model",
					"reasons": []string{"private-reason"}, "useCases": []string{"private-use"},
				}
				switch prompt {
				case "stale buffering":
					params["turnId"] = "other-turn"
				case "invalid buffering":
					params["useCases"] = []any{nil}
				case "model metadata reroute":
					params["modelRerouted"] = true
				}
				notice("model/safetyBuffering/updated", params)
			}
			verification := func(values ...string) {
				params := map[string]any{"threadId": threadID, "turnId": turnID, "verifications": values}
				if prompt == "foreign verification" {
					params["threadId"] = "other-thread"
				}
				notice("model/verification", params)
			}
			if prompt == "model notices" {
				buffering(false)
				buffering(true)
			}
			autoReview := func(id, status string) {
				action := map[string]any{"type": "command", "source": "shell", "command": "private command", "cwd": "/private"}
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "reviewId": id, "targetItemId": itemID,
					"startedAtMs": 1, "action": action,
					"review": map[string]string{"status": status, "rationale": "private rationale"},
				}
				if id == "private-network" {
					params["targetItemId"] = nil
					params["action"] = map[string]any{
						"type": "networkAccess", "protocol": "https", "host": "private.invalid",
						"port": 443, "target": "private target",
					}
				}
				if status == "inProgress" {
					notice("item/autoApprovalReview/started", params)
					return
				}
				params["decisionSource"] = "agent"
				params["completedAtMs"] = 2
				switch prompt {
				case "review swap":
					action["command"] = "changed command"
				case "review stale":
					params["turnId"] = "stale-turn"
				case "review source":
					params["decisionSource"] = "unknown"
				}
				notice("item/autoApprovalReview/completed", params)
			}
			switch prompt {
			case "auto reviews", "review swap", "review stale", "review conflict", "review source":
				autoReview("private-command", "inProgress")
			}
			hookNotice := func(method, status string) {
				run := map[string]any{
					"id": "private-id", "eventName": "userPromptSubmit", "scope": "turn",
					"handlerType": "command", "executionMode": "sync", "status": status,
					"sourcePath": "/private/path", "displayOrder": 0, "startedAt": 1,
					"entries": []any{map[string]string{"kind": "warning", "text": "private message"}},
				}
				notice(method, map[string]any{"threadId": threadID, "turnId": turnID, "run": run})
			}
			if prompt == "server startup" {
				notice("mcpServer/startupStatus/updated", map[string]string{
					"name": "private-a", "threadId": threadID, "status": "ready",
				})
			}
			if prompt == "guardian notices" {
				notice("guardianWarning", map[string]string{"threadId": threadID, "message": "private early guardian"})
			}
			if prompt == "early notices" {
				notice("warning", map[string]string{"threadId": threadID, "message": "private early warning"})
				notice("error", map[string]any{
					"threadId": threadID, "turnId": turnID, "willRetry": false,
					"error": map[string]string{"message": "private early error", "codexErrorInfo": "contextWindowExceeded"},
				})
			}
			if prompt == "hook progress" {
				hookNotice("hook/started", "running")
			}
			if prompt == "goal progress" {
				notice("thread/goal/updated", map[string]any{
					"threadId": threadID, "turnId": turnID,
					"goal": map[string]any{
						"threadId": threadID, "objective": "early private objective", "status": "active",
						"tokensUsed": 99, "timeUsedSeconds": 0, "createdAt": 1, "updatedAt": 1,
					},
				})
			}
			if prompt == "tool progress" {
				itemNotice("item/started", "mcpToolCall", "inProgress", "")
				notice("item/mcpToolCall/progress", map[string]string{
					"threadId": threadID, "turnId": turnID, "itemId": itemID, "message": "private early progress",
				})
			}
			if prompt == "stream and steer" {
				itemNotice("item/started", "agentMessage", "", "")
			}
			response(map[string]any{"turn": map[string]string{"id": turnID, "status": "inProgress"}})
			if prompt == "disconnect after ack" {
				return nil
			}
			notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "active"}})
			switch prompt {
			case "model notices":
				buffering(true)
				verification([]string{}...)
				verification("trustedAccessForCyber")
				verification("trustedAccessForCyber")
				buffering(false)
				buffering(false)
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Original reply")
				terminalNotice("completed")
				continue
			case "model reroute":
				notice("model/rerouted", map[string]string{
					"threadId": threadID, "turnId": turnID, "fromModel": appserversupervisor.PinnedModel,
					"toModel": "private-model", "reason": "highRiskCyberActivity",
				})
				continue
			case "model metadata reroute", "stale buffering", "invalid buffering":
				buffering(true)
				continue
			case "foreign verification":
				verification("trustedAccessForCyber")
				continue
			case "invalid verification":
				verification("unexpected")
				continue
			case "auto reviews":
				autoReview("private-command", "inProgress")
				autoReview("private-network", "inProgress")
				autoReview("private-network", "denied")
				autoReview("private-network", "denied")
				autoReview("private-command", "approved")
				autoReview("private-expired", "timedOut")
				autoReview("private-aborted", "aborted")
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Reply after reviews")
				terminalNotice("completed")
				continue
			case "review conflict":
				autoReview("private-command", "approved")
				autoReview("private-command", "denied")
				continue
			case "review swap", "review stale", "review source":
				autoReview("private-command", "approved")
				continue
			case "account update":
				notice("account/updated", map[string]string{"authMode": "chatgpt", "planType": "enterprise_cbp_usage_based"})
				continue
			case "login completed", "login failed":
				notice("account/login/completed", map[string]any{
					"success": prompt == "login completed", "loginId": "private-login", "error": "private-detail",
				})
				continue
			case "native delegation", "native completion", "foreign delegation", "stale delegation":
				method := "item/started"
				item := map[string]any{
					"id": "private-item", "type": "collabAgentToolCall", "tool": "spawnAgent",
					"senderThreadId": threadID, "receiverThreadIds": []string{"private-child"},
					"status": "inProgress", "prompt": "private-instruction",
					"agentsStates": map[string]any{"private-child": map[string]string{
						"status": "running", "message": "private-report",
					}},
				}
				params := map[string]any{"threadId": threadID, "turnId": turnID, "item": item}
				switch prompt {
				case "native completion":
					method = "item/completed"
					item["status"] = "completed"
				case "foreign delegation":
					item["senderThreadId"] = "private-foreign"
				case "stale delegation":
					params["turnId"] = "private-stale"
				}
				notice(method, params)
				continue
			case "thread closed":
				notice("thread/closed", map[string]string{"threadId": threadID})
				continue
			case "thread deleted":
				notice("thread/deleted", map[string]string{"threadId": threadID})
				continue
			case "foreign thread deleted":
				notice("thread/deleted", map[string]string{"threadId": "private-other-thread"})
				continue
			case "malformed thread closed":
				notice("thread/closed", map[string]string{"threadId": threadID, "extra": "private-field"})
				continue
			case "fork parent", "fork child", "fork child resume":
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", prompt)
				terminalNotice("completed")
				continue
			case fixtureFilePrompt, fixtureFilesPrompt:
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "file span received")
				terminalNotice("completed")
				continue
			case fixtureSkillPrompt:
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "skill received")
				terminalNotice("completed")
				continue
			case fixtureImagePrompt:
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "image received")
				terminalNotice("completed")
				continue
			case "permission request":
				id := uint64(0)
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "itemId": itemID, "cwd": workspace,
					"startedAtMs": 1, "reason": "private reason",
					"permissions": map[string]any{
						"fileSystem": map[string]any{"write": []string{filepath.Join(workspace, "private")}},
					},
				}
				if err := encoder.Encode(fakeEnvelope{ID: &id, Method: "item/permissions/requestApproval", Params: params}); err != nil {
					return err
				}
				continue
			case "misdirected patch output":
				itemNotice("item/started", "commandExecution", "inProgress", "")
				notice("item/fileChange/outputDelta", map[string]string{
					"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": "private output",
				})
				continue
			case "misdirected progress":
				itemNotice("item/started", "commandExecution", "inProgress", "")
				notice("item/mcpToolCall/progress", map[string]string{
					"threadId": threadID, "turnId": turnID, "itemId": itemID, "message": "wrong type",
				})
				continue
			case "guardian notices", "invalid guardian", "invalid windows", "provider notices", "early notices", "wrong warning target", "invalid warning", "stale error", "sign-in notices":
				notice("warning", map[string]string{"threadId": "unrelated", "message": "private other"})
				notice("guardianWarning", map[string]string{"threadId": "unrelated", "message": "private other"})
				switch prompt {
				case "guardian notices":
					notice("guardianWarning", map[string]string{"threadId": threadID, "message": "private duplicate"})
					notice("warning", map[string]string{"threadId": threadID, "message": "private ordinary"})
					notice("windows/worldWritableWarning", map[string]any{
						"extraCount": 0, "failedScan": true, "samplePaths": []string{},
					})
				case "invalid guardian":
					notice("guardianWarning", map[string]any{"threadId": nil, "message": "private global"})
				case "invalid windows":
					notice("windows/worldWritableWarning", map[string]any{
						"extraCount": 1, "failedScan": false, "samplePaths": []any{nil},
					})
				case "invalid warning":
					notice("warning", map[string]any{"threadId": threadID, "message": nil})
				case "sign-in notices":
					for _, status := range []any{nil, 401, 401, 401} {
						notice("error", map[string]any{
							"threadId": threadID, "turnId": turnID, "willRetry": true,
							"error": map[string]any{
								"message": "private body 401",
								"codexErrorInfo": map[string]any{
									"responseStreamDisconnected": map[string]any{"httpStatusCode": status},
								},
							},
						})
					}
					notice("error", map[string]any{
						"threadId": threadID, "turnId": turnID, "willRetry": false,
						"error": map[string]string{"message": "private diagnostic", "codexErrorInfo": "unauthorized"},
					})
				case "provider notices", "stale error":
					target := turnID
					if prompt == "stale error" {
						target = "other-turn"
					} else {
						notice("warning", map[string]string{"message": "private global"})
						for i := 0; i < 2; i++ {
							notice("warning", map[string]string{"threadId": threadID, "message": "private local"})
						}
					}
					for _, repeating := range []bool{true, true, false} {
						notice("error", map[string]any{
							"threadId": threadID, "turnId": target, "willRetry": repeating,
							"error": map[string]string{"message": "private error", "codexErrorInfo": "serverOverloaded"},
						})
					}
				}
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Recovered reply")
				terminalNotice("completed")
				continue
			case "server startup":
				for i := 0; i < 2; i++ {
					notice("mcpServer/startupStatus/updated", map[string]string{
						"name": "private-b", "threadId": threadID, "status": "failed",
						"error": "private diagnostic", "failureReason": "reauthenticationRequired",
					})
				}
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Assistant reply")
				terminalNotice("completed")
				continue
			case "configuration notices":
				if os.Getenv("AGENTS_CODEX_FIXTURE_NOTICES") == "malformed" {
					notice("configWarning", map[string]any{"summary": nil})
				}
				if os.Getenv("AGENTS_CODEX_FIXTURE_NOTICES") != "startup" {
					configurationNotices()
					configurationNotices()
				}
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Reply after notices")
				terminalNotice("completed")
				continue
			case "completed plan", "oversized plan", "invalid plan text", "blank plan", "failed plan", "misdirected plan", "empty plan delta":
				kind := "plan"
				status := ""
				text := "- [pending] Inspect <sample>\nVerify"
				switch prompt {
				case "oversized plan":
					text = strings.Repeat("a", 8192)
				case "invalid plan text":
					text = "hidden\u202Etext"
				case "blank plan":
					text = " \t"
				case "failed plan":
					status = "failed"
				case "misdirected plan":
					kind = "agentMessage"
				}
				itemNotice("item/started", kind, "", "")
				fragments := []string{"discarded draft", "revised draft"}
				if prompt == "empty plan delta" {
					fragments = []string{""}
				}
				for _, fragment := range fragments {
					notice("item/plan/delta", map[string]string{
						"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": fragment,
					})
				}
				itemNotice("item/completed", kind, status, text)
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Final answer")
				terminalNotice("completed")
				continue
			case "reasoning content", "reasoning summary", "reasoning part",
				"misdirected reasoning", "stale reasoning", "invalid reasoning", "empty reasoning":
				kind := "reasoning"
				if prompt == "misdirected reasoning" {
					kind = "agentMessage"
				}
				itemNotice("item/started", kind, "", "")
				fields := map[string]any{"threadId": threadID, "turnId": turnID, "itemId": itemID}
				method := "item/reasoning/textDelta"
				switch prompt {
				case "reasoning part":
					method = "item/reasoning/summaryPartAdded"
					fields["summaryIndex"] = 0
				case "reasoning summary":
					method = "item/reasoning/summaryTextDelta"
					fields["summaryIndex"] = 0
					fields["delta"] = "private summary"
				default:
					fields["contentIndex"] = 0
					fields["delta"] = "private content"
					if prompt == "empty reasoning" {
						fields["delta"] = ""
					}
					if prompt == "stale reasoning" {
						fields["itemId"] = "earlier-item"
					}
					if prompt == "invalid reasoning" {
						delete(fields, "contentIndex")
					}
				}
				notice(method, fields)
				notice(method, fields)
				if prompt == "reasoning part" {
					fields["delta"] = "private summary"
					notice("item/reasoning/summaryTextDelta", fields)
				}
				itemNotice("item/completed", kind, "", "")
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Final answer")
				terminalNotice("completed")
				continue
			case "compaction", "legacy compaction", "unrelated compaction":
				legacy := map[string]string{"threadId": threadID, "turnId": turnID}
				if prompt == "unrelated compaction" {
					legacy["turnId"] = "different-turn"
					notice("thread/compacted", legacy)
					continue
				}
				if prompt == "compaction" {
					params := map[string]any{
						"threadId": threadID, "turnId": turnID,
						"item": map[string]string{"id": "compact-1", "type": "contextCompaction"},
					}
					notice("item/started", params)
					notice("thread/compacted", legacy)
					notice("item/completed", params)
				}
				notice("thread/compacted", legacy)
				notice("thread/compacted", legacy)
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "Reply after compaction")
				terminalNotice("completed")
				continue
			case "hook progress":
				itemNotice("item/started", "agentMessage", "", "")
				hookNotice("hook/completed", "failed")
				itemNotice("item/completed", "agentMessage", "", "Reply after hook")
				terminalNotice("completed")
				continue
			case "goal progress":
				itemNotice("item/started", "agentMessage", "", "")
				clearGoal := func() {
					notice("thread/goal/cleared", map[string]string{"threadId": threadID})
				}
				for i, status := range []string{"active", "active", "paused"} {
					goal := map[string]any{
						"threadId": threadID, "objective": "private objective", "status": status,
						"tokensUsed": 100 + i, "timeUsedSeconds": i, "createdAt": 1, "updatedAt": i + 1,
					}
					notice("thread/goal/updated", map[string]any{"threadId": threadID, "turnId": turnID, "goal": goal})
				}
				clearGoal()
				clearGoal()
				itemNotice("item/completed", "agentMessage", "", "")
				terminalNotice("completed")
				continue
			case "tool progress":
				for range 3 {
					notice("item/mcpToolCall/progress", map[string]string{
						"threadId": threadID, "turnId": turnID, "itemId": itemID, "message": "private result",
					})
				}
				itemNotice("item/completed", "mcpToolCall", "failed", "")
				itemNotice("item/started", "fileChange", "inProgress", "")
				itemNotice("item/completed", "fileChange", "completed", "")
				terminalNotice("completed")
				continue
			case "declined tools":
				for _, kind := range []string{"commandExecution", "fileChange"} {
					itemNotice("item/started", kind, "inProgress", "")
					itemNotice("item/completed", kind, "declined", "")
				}
				terminalNotice("completed")
				continue
			case "terminal preview":
				interaction := func(input string) {
					notice("item/commandExecution/terminalInteraction", map[string]string{
						"threadId": threadID, "turnId": turnID, "itemId": itemID,
						"processId": "12345", "stdin": input,
					})
				}
				for _, output := range []string{"private-aggregate", "private-stream"} {
					notice("item/started", map[string]any{
						"threadId": threadID, "turnId": turnID,
						"item": map[string]string{
							"id": itemID, "type": "commandExecution", "status": "inProgress", "processId": "12345",
						},
					})
					emitOutput := func(delta string) {
						notice("item/commandExecution/outputDelta", map[string]string{
							"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": delta,
						})
					}
					if output == "private-aggregate" {
						interaction("")
						interaction("")
						emitOutput("")
						interaction("")
						interaction("private-stdin")
					} else {
						emitOutput("private-")
						emitOutput("stream\x1b[31m\r")
						emitOutput("")
						emitOutput("\n10%\r20%\r\nDone\r")
						interaction("")
						emitOutput("\n")
						interaction("")
						emitOutput("Finishing")
						interaction("")
						interaction("")
					}
					notice("item/completed", map[string]any{
						"threadId": threadID, "turnId": turnID,
						"item": map[string]any{
							"id": itemID, "type": "commandExecution", "status": "completed",
							"aggregatedOutput": output, "exitCode": 0,
						},
					})
				}
				terminalNotice("completed")
				continue
			case "MCP accept", "MCP decline", "MCP cancel", "MCP other server", "MCP other turn", "MCP no tool",
				"MCP pair accept", "MCP pair decline", "MCP pair cancel", "MCP unknown dialect",
				"MCP list accept", "MCP list empty", "MCP list omit", "MCP list decline", "MCP list cancel",
				"MCP boolean true", "MCP boolean false", "MCP boolean decline", "MCP boolean cancel", "MCP string false",
				"stop MCP", "stop MCP wrong ID", "stop MCP duplicate", "stop MCP no terminal", "stop MCP late resolution":
				if prompt != "MCP no tool" {
					notice("item/started", map[string]any{
						"threadId": threadID, "turnId": turnID,
						"item": map[string]string{"id": itemID, "type": "mcpToolCall", "status": "inProgress", "server": "local-tools", "tool": "format"},
					})
				}
				questionReplyID = 83
				if err := sendFakeMCPChoice(encoder, threadID, turnID, questionReplyID, prompt); err != nil {
					return err
				}
				continue
			case fixtureQuestionForm:
				questionReplyID = 82
				if err := sendFakeQuestionForm(encoder, threadID, turnID, questionReplyID); err != nil {
					return err
				}
				continue
			case "request user input", "request user input then stop", "request secret input", "drop answer transport", "unrelated question",
				fixtureResolveAnsweredQuestion, fixtureHoldAnsweredQuestion, fixtureAskNextQuestion:
				if prompt == "unrelated question" {
					itemNotice("item/started", "agentMessage", "", "")
				}
				questionReplyID = 80
				if err := sendFakeQuestion(encoder, threadID, turnID, questionReplyID, prompt == "request secret input"); err != nil {
					return err
				}
				if prompt == "drop answer transport" {
					if err := os.Stdin.Close(); err != nil {
						return err
					}
					// Stay alive so the bridge must handle the failed write,
					// independently of an App Server exit.
					time.Sleep(5 * time.Second)
					return nil
				}
				continue
			}
			if prompt == "request patch" || revisedPatchFixture(prompt) {
				change := map[string]any{
					"path": filepath.Join(workspace, "example.txt"),
					"kind": map[string]string{"type": "add"},
					"diff": "+sample\n",
				}
				item := map[string]any{"id": itemID, "type": "fileChange", "status": "inProgress", "changes": []any{change}}
				notice("item/started", map[string]any{"threadId": threadID, "turnId": turnID, "item": item})
				if prompt != "request patch" {
					notice("item/fileChange/outputDelta", map[string]string{
						"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": "private output",
					})
					for _, diff := range []string{"+intermediate\n", "+latest\n"} {
						change["diff"] = diff
						notice("item/fileChange/patchUpdated", map[string]any{
							"threadId": threadID, "turnId": turnID, "itemId": itemID, "changes": []any{change},
						})
					}
					if prompt == "unavailable patch" {
						notice("item/fileChange/patchUpdated", map[string]any{
							"threadId": threadID, "turnId": turnID, "itemId": itemID, "changes": []any{},
						})
					}
				}
				id := uint64(0)
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "itemId": itemID,
					"startedAtMs": 1710000000000,
				}
				if prompt == "conflicting patch" {
					params["patch"] = "+different change\n"
				}
				if err := encoder.Encode(fakeEnvelope{ID: &id, Method: "item/fileChange/requestApproval", Params: params}); err != nil {
					return err
				}
				continue
			}
			if prompt == "request approval" || prompt == "request approval then interrupt" || prompt == "restricted approval" {
				itemNotice("item/started", "commandExecution", "inProgress", "")
				id := uint64(0)
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "itemId": itemID, "command": "pwd", "cwd": workspace,
					"environmentId": "local", "startedAtMs": 10, "commandActions": []map[string]string{{"type": "unknown", "command": "pwd"}},
				}
				if prompt == "request approval" {
					// Native 0.144.1 offers a persistent alternative alongside
					// the one-time choice. Only the latter may reach the wire.
					proposal := []string{"pwd"}
					params["proposedExecpolicyAmendment"] = proposal
					params["availableDecisions"] = []any{
						"accept",
						map[string]any{"acceptWithExecpolicyAmendment": map[string]any{"execpolicy_amendment": proposal}},
						"cancel",
					}
				}
				if prompt == "restricted approval" {
					params["availableDecisions"] = []string{"decline", "cancel"}
				}
				_ = encoder.Encode(fakeEnvelope{ID: &id, Method: "item/commandExecution/requestApproval", Params: params})
				continue
			}
			if prompt == "replace diff" {
				for _, diff := range []string{"+first", "", strings.Repeat("x", 8193), "+hidden\u202e", "+last"} {
					notice("turn/diff/updated", map[string]string{"threadId": threadID, "turnId": turnID, "diff": diff})
				}
				itemNotice("item/started", "agentMessage", "", "")
				itemNotice("item/completed", "agentMessage", "", "finished")
				terminalNotice("completed")
				continue
			}
			if prompt == "stream and steer" {
				notice("turn/plan/updated", map[string]any{
					"threadId": threadID, "turnId": turnID, "explanation": "Earlier work:\n- [completed] Build",
					"plan": []map[string]string{{"step": "Inspect workspace", "status": "pending"}},
				})
				notice("turn/diff/updated", map[string]string{"threadId": threadID, "turnId": turnID, "diff": "+example"})
			}
			if prompt != "stream and steer" {
				itemNotice("item/started", "agentMessage", "", "")
			}
			if prompt == "total only update" {
				itemNotice("item/completed", "agentMessage", "", "final answer")
				noticeUsage(notice, threadID, turnID)
				if quotaEnabled {
					for range 2 {
						notice("account/rateLimits/updated", map[string]any{
							"rateLimits": map[string]string{"rateLimitReachedType": "rate_limit_reached", "limitName": "private"},
						})
					}
				}
				notice("thread/tokenUsage/updated", map[string]any{
					"threadId": threadID, "turnId": turnID, "tokenUsage": map[string]int{"totalTokens": 240},
				})
				terminalNotice("completed")
			} else if prompt == "resume with no deltas" {
				itemNotice("item/completed", "agentMessage", "", "final answer")
				if os.Getenv("AGENTS_CODEX_FIXTURE_COMPACTED") == "1" {
					notice("thread/tokenUsage/updated", fixtureCompactionEstimate(threadID, turnID))
				}
				noticeUsage(notice, threadID, turnID)
				terminalNotice("completed")
			} else {
				notice("item/agentMessage/delta", map[string]string{"threadId": threadID, "turnId": turnID, "itemId": itemID, "delta": "draft"})
			}
		case "turn/steer":
			var params struct {
				ExpectedTurnID string             `json:"expectedTurnId"`
				ThreadID       string             `json:"threadId"`
				Input          []fixtureTurnInput `json:"input"`
			}
			if json.Unmarshal(request.Params, &params) != nil || params.ExpectedTurnID != turnID || params.ThreadID != threadID {
				return errors.New("incorrect steering correlation")
			}
			if prompt == "reject image steer" && len(params.Input) > 1 {
				if err := verifyFixtureImageInput(params.Input); err != nil {
					return err
				}
				refusal := map[string]any{
					"id":    request.ID,
					"error": map[string]any{"code": -32602, "message": "private input details"},
				}
				if err := encoder.Encode(refusal); err != nil {
					return err
				}
				continue
			}
			if prompt == "reject image steer" && (len(params.Input) != 1 || params.Input[0].Text != "continue original") {
				return errors.New("unexpected fallback after refused image steering")
			}
			if prompt == "image steer" {
				if err := verifyFixtureImageInput(params.Input); err != nil {
					return err
				}
			}
			if prompt == "approval before steer reply" {
				id := request.ID
				waitingSteerReply = &id
				itemNotice("item/completed", "agentMessage", "", "draft")
				itemNotice("item/started", "commandExecution", "inProgress", "")
				approvalID := uint64(0)
				params := map[string]any{
					"threadId": threadID, "turnId": turnID, "itemId": itemID,
					"command": "pwd", "cwd": workspace, "startedAtMs": 10,
				}
				_ = encoder.Encode(fakeEnvelope{ID: &approvalID, Method: "item/commandExecution/requestApproval", Params: params})
				continue
			}
			if prompt == "busy image steer" {
				if len(params.Input) != 2 || params.Input[0].Text != "Inspect this" || params.Input[1].Type != "image" {
					return errors.New("busy correction reached the provider")
				}
				marker := os.Getenv("AGENTS_CODEX_FIXTURE_STEER_MARKER")
				if err := os.WriteFile(marker, nil, 0o600); err != nil {
					return err
				}
				continue
			}
			if prompt == "hold steer" || prompt == "hold steer and interrupt" || prompt == fixtureSteerStopPrompt || prompt == fixtureLateInterrupt {
				marker := os.Getenv("AGENTS_CODEX_FIXTURE_STEER_MARKER")
				if err := os.WriteFile(marker, nil, 0o600); err != nil {
					return err
				}
				if prompt == fixtureSteerStopPrompt {
					if err := waitForFixtureMarker(marker + ".release"); err != nil {
						return err
					}
					response(map[string]string{"turnId": turnID})
				}
				continue
			}
			response(map[string]string{"turnId": turnID})
			itemNotice("item/completed", "agentMessage", "", "draft")
			noticeUsage(notice, threadID, turnID)
			terminalNotice("completed")
		case "turn/interrupt":
			switch prompt {
			case fixtureStartStopPrompt, fixtureSteerStopPrompt, fixtureResolveAnsweredQuestion, fixtureAskNextQuestion, fixtureUnansweredInterrupt, fixtureLateInterrupt, "hold steer", "hold steer and interrupt":
				var params struct {
					ThreadID string `json:"threadId"`
					TurnID   string `json:"turnId"`
				}
				if json.Unmarshal(request.Params, &params) != nil || params.ThreadID != threadID || params.TurnID != turnID {
					return errors.New("incorrect interrupt correlation")
				}
				marker := os.Getenv("AGENTS_CODEX_FIXTURE_STEER_MARKER")
				if prompt == fixtureResolveAnsweredQuestion || prompt == fixtureAskNextQuestion {
					marker = os.Getenv(fixtureQuestionMarker)
				}
				if err := os.WriteFile(marker+".interrupt", nil, 0o600); err != nil {
					return err
				}
			}
			if prompt == "hold steer and interrupt" || prompt == fixtureUnansweredInterrupt {
				continue
			}
			response(struct{}{})
			if strings.HasPrefix(prompt, "stop MCP") {
				if questionReplyID != 83 {
					return errors.New("expected unanswered MCP request")
				}
				if prompt == "stop MCP wrong ID" {
					questionReplyID++
				}
				resolved := map[string]any{"threadId": threadID, "requestId": questionReplyID}
				if prompt == "stop MCP late resolution" {
					notice("turn/completed", map[string]any{"threadId": threadID, "turn": map[string]string{"id": turnID, "status": "interrupted"}})
					notice("serverRequest/resolved", resolved)
					notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "idle"}})
					continue
				}
				notice("serverRequest/resolved", resolved)
				if prompt == "stop MCP duplicate" {
					notice("serverRequest/resolved", resolved)
				}
				if prompt == "stop MCP no terminal" {
					return nil
				}
			}
			if prompt == fixtureLateInterrupt {
				time.Sleep(3200 * time.Millisecond)
			}
			terminalNotice("interrupted")
		case "":
			if questionReplyID == 83 {
				if err := verifyFakeMCPChoice(prompt, request.ID, request.Result); err != nil {
					return err
				}
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": questionReplyID})
				questionReplyID = 0
				itemNotice("item/completed", "mcpToolCall", "completed", "")
				terminalNotice("completed")
				continue
			}
			if prompt == fixtureQuestionForm {
				if err := verifyFakeForm(request.ID, request.Result, questionReplyID); err != nil {
					return err
				}
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": questionReplyID})
				questionReplyID = 0
				terminalNotice("completed")
				continue
			}
			if questionReplyID != 0 {
				if prompt != "request user input" && questionReplyID == 81 {
					return errors.New("received an unwanted answer")
				}
				switch prompt {
				case "request user input", fixtureResolveAnsweredQuestion, fixtureHoldAnsweredQuestion, fixtureAskNextQuestion:
				default:
					return errors.New("received an unwanted answer")
				}
				if err := verifyFakeAnswer(request.ID, request.Result, questionReplyID); err != nil {
					return err
				}
				if prompt == fixtureHoldAnsweredQuestion {
					continue
				}
				if prompt == fixtureResolveAnsweredQuestion || prompt == fixtureAskNextQuestion {
					if err := waitForFixtureMarker(os.Getenv(fixtureQuestionMarker) + ".release"); err != nil {
						return err
					}
				}
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": questionReplyID})
				if prompt == fixtureResolveAnsweredQuestion {
					questionReplyID = 0
					continue
				}
				if questionReplyID == 80 {
					questionReplyID++
					if err := sendFakeQuestion(encoder, threadID, turnID, questionReplyID, false); err != nil {
						return err
					}
					if prompt == fixtureAskNextQuestion {
						if err := os.WriteFile(os.Getenv(fixtureQuestionMarker)+".next", nil, 0o600); err != nil {
							return err
						}
					}
				} else {
					terminalNotice("completed")
				}
				continue
			}
			if prompt == "permission request" {
				if request.ID != 0 || string(request.Result) != `{"permissions":{}}` {
					return errors.New("expected empty permission grant")
				}
				continue
			}
			var result struct {
				Decision string `json:"decision"`
			}
			if request.ID != 0 || json.Unmarshal(request.Result, &result) != nil {
				return errors.New("uncorrelated approval decision")
			}
			if prompt == "request patch" && result.Decision == "accept" {
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": request.ID})
				itemNotice("item/completed", "fileChange", "completed", "")
				terminalNotice("completed")
				continue
			}
			if (prompt == "restricted approval" || revisedPatchFixture(prompt)) && result.Decision == "decline" {
				continue
			}
			if prompt == "approval before steer reply" && waitingSteerReply != nil && result.Decision == "accept" {
				_ = encoder.Encode(fakeEnvelope{ID: waitingSteerReply, Result: map[string]string{"turnId": turnID}})
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": request.ID})
				itemNotice("item/completed", "commandExecution", "completed", "")
				terminalNotice("completed")
				continue
			}
			if (prompt != "request approval" && prompt != "request approval then interrupt") || result.Decision != "accept" {
				return errors.New("uncorrelated approval decision")
			}
			if prompt == "request approval then interrupt" {
				time.Sleep(100 * time.Millisecond)
				notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": request.ID})
				continue
			}
			notice("thread/status/changed", map[string]any{"threadId": threadID, "status": map[string]string{"type": "idle"}})
			notice("serverRequest/resolved", map[string]any{"threadId": threadID, "requestId": request.ID})
			itemNotice("item/completed", "commandExecution", "completed", "")
			terminalNotice("completed")
		default:
			return errors.New("unexpected request method")
		}
	}
}

func noticeUsage(notice func(string, any), threadID, turnID string) {
	usage := map[string]int{"inputTokens": 11, "outputTokens": 2, "cachedInputTokens": 0, "reasoningOutputTokens": 1, "totalTokens": 13}
	total := map[string]int{"inputTokens": 110, "outputTokens": 20, "cachedInputTokens": 0, "reasoningOutputTokens": 1, "totalTokens": 130}
	notice("thread/tokenUsage/updated", map[string]any{
		"threadId": threadID, "turnId": turnID, "tokenUsage": map[string]any{"last": usage, "total": total, "modelContextWindow": 128000},
	})
}
