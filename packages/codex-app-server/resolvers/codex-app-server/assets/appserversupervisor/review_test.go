package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func TestReviewTargetValidation(t *testing.T) {
	for _, target := range []ReviewTarget{
		{Type: "uncommittedChanges"},
		{Type: "baseBranch", Branch: "origin/release-1.2"},
		{Type: "baseBranch", Branch: strings.Repeat("a", maxReviewBranchBytes)},
		{Type: "commit", SHA: strings.Repeat("a", 40)},
		{Type: "commit", SHA: strings.Repeat("0", 64)},
		{Type: "custom", Instructions: "Review café\n\tCheck the tests"},
		{Type: "custom", Instructions: strings.Repeat("é", maxReviewInstructionsBytes/2)},
	} {
		if err := target.Validate(); err != nil {
			t.Errorf("valid %s target rejected: %v", target.Type, err)
		}
	}

	for _, target := range []ReviewTarget{
		{},
		{Type: "uncommittedChanges", Branch: "main"},
		{Type: "baseBranch", Branch: "main", Instructions: "irrelevant"},
		{Type: "commit", SHA: "abc123"},
		{Type: "commit", SHA: strings.Repeat("A", 40)},
		{Type: "commit", SHA: strings.Repeat("a", 40), Branch: "main"},
		{Type: "custom", Instructions: ""},
		{Type: "custom", Instructions: " \t\n"},
		{Type: "custom", Instructions: "a\rb"},
		{Type: "custom", Instructions: "a\x00b"},
		{Type: "custom", Instructions: "a\u202Eb"},
		{Type: "custom", Instructions: "\xff"},
		{Type: "custom", Instructions: strings.Repeat("a", maxReviewInstructionsBytes+1)},
		{Type: "custom", Instructions: "valid", SHA: strings.Repeat("a", 40)},
	} {
		if err := target.Validate(); err == nil {
			t.Errorf("invalid %s target accepted", target.Type)
		}
	}

	for _, branch := range []string{
		"", "HEAD", "-option", ".hidden", "/main", "origin/", "origin//main", "a..b",
		"origin/.hidden", "origin/a.lock/b", "origin/a.", "main^", "main@{upstream}", "a b",
		"café", "origin\\branch", strings.Repeat("a", maxReviewBranchBytes+1),
	} {
		if err := (ReviewTarget{Type: "baseBranch", Branch: branch}).Validate(); err == nil {
			t.Errorf("invalid branch accepted: %q", branch)
		}
	}
}

func TestReviewUsesExactClaimAndCommitsOnlyAuthoritativeResult(t *testing.T) {
	activity := make(chan TransientActivity, 4)
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, func(value TransientActivity) {
		activity <- value
	})
	target := ReviewTarget{Type: "custom", Instructions: "private instructions\n\tkeep exact"}
	claims := make(chan struct{}, 2)
	_, err := s.StartReviewWithClaim(context.Background(), thread, policy, target, func() error {
		claims <- struct{}{}
		return errors.New("fixture claim rejected")
	})
	if !errors.Is(err, ErrClaimRejected) || len(claims) != 1 || s.TurnStartPending() {
		t.Fatalf("rejected claim: %v, count %d, pending %t", err, len(claims), s.TurnStartPending())
	}

	started := make(chan reviewStartResult, 1)
	go func() {
		turn, err := s.StartReviewWithClaim(context.Background(), thread, policy, target, func() error {
			claims <- struct{}{}
			return nil
		})
		started <- reviewStartResult{turn, err}
	}()
	params := requestParams(t, lifecycleRequest(t, scanner, "review/start", 6))
	expected := map[string]any{
		"threadId": "thread-1",
		"delivery": "inline",
		"target": map[string]any{
			"type":         "custom",
			"instructions": target.Instructions,
		},
	}
	if !reflect.DeepEqual(params, expected) || len(claims) != 2 || !s.TurnStartPending() {
		t.Fatalf("native request = %#v, claims = %d, pending = %t", params, len(claims), s.TurnStartPending())
	}

	// Before acknowledgement, queue the mode entry and bind it to the turn
	// returned by the provider. Neither its label nor the echoed input is output.
	reviewItem(t, child, "started", "review-enter", reviewEnterItem, "private label")
	reviewItem(t, child, "completed", "review-enter", reviewEnterItem, "private label")
	acknowledgeInterrupt(t, child, 6, reviewReply("thread-1"))
	result := <-started
	if result.err != nil || result.turn.Correlation.InteractionID != "review-turn" {
		t.Fatalf("review start result = %+v", result)
	}
	requireReviewSummary(t, s, "turn_started")
	requireReviewSummary(t, s, "item_started")
	requireReviewSummary(t, s, "item_completed")

	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":{"type":"active","activeFlags":[]}}`)
	requireReviewSummary(t, s, "thread_active")
	reviewNativeStart(t, child, "thread-1", "review-engine-turn")
	if event := nextEvent(t, s); event.Summary != "turn_started" || event.Correlation != result.turn.Correlation {
		t.Fatalf("review native start exposed a different identity: %+v", event)
	}
	reviewItem(t, child, "started", "native-draft", "agentMessage", "")
	requireReviewSummary(t, s, "item_started")
	sendNotification(t, child, "item/agentMessage/delta", `{"threadId":"thread-1","turnId":"review-turn","itemId":"native-draft","delta":"private raw JSON draft"}`)
	requireReviewSummary(t, s, "item_progress")
	sendNotification(t, child, "item/started", `{"threadId":"thread-1","turnId":"review-turn","item":{"id":"inspect-command","type":"commandExecution","status":"inProgress"}}`)
	requireReviewSummary(t, s, "item_started")
	sendNotification(t, child, "item/completed", `{"threadId":"thread-1","turnId":"review-turn","item":{"id":"inspect-command","type":"commandExecution","status":"completed"}}`)
	requireReviewSummary(t, s, "item_completed")
	if len(activity) != 1 || (<-activity).Tool != "Command execution" {
		t.Fatal("review draft blocked or leaked through the following command")
	}

	const resultText = "The final review"
	reviewItem(t, child, "started", "review-exit", reviewExitItem, resultText)
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "completed", "review-exit", reviewExitItem, resultText)
	requireReviewSummary(t, s, "item_completed")
	reviewItem(t, child, "started", "review_rollout_assistant", "agentMessage", resultText)
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "completed", "review_rollout_assistant", "agentMessage", resultText)
	requireReviewSummary(t, s, "item_completed")
	if len(activity) != 0 {
		t.Fatal("review activity escaped before the successful terminal event")
	}
	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":{"type":"idle"}}`)
	sendNotification(t, child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"review-turn","status":"completed"}}`)
	requireReviewSummary(t, s, "turn_completed")
	requireReviewSummary(t, s, "thread_idle")
	if len(activity) != 0 {
		t.Fatal("the review result escaped through transient activity")
	}
	other := result.turn.Correlation
	other.InteractionID = "review-engine-turn"
	if text, ok := s.CompletedTurnTextFor(other); ok || text != "" {
		t.Fatal("the native interrupt ID retrieved the completed result")
	}
	if text, ok := s.CompletedTurnTextFor(result.turn.Correlation); !ok || text != resultText {
		t.Fatalf("completed turn text = %q, %t", text, ok)
	}
	if text, ok := s.CompletedTurnTextFor(result.turn.Correlation); ok || text != "" {
		t.Fatal("the completed review was available twice")
	}

	audit, err := s.audit.store.Load(context.Background(), s.audit.evidence)
	if err != nil {
		t.Fatal(err)
	}
	for _, private := range []string{"private instructions", "private label", "private raw JSON draft", "review-engine-turn", resultText} {
		if strings.Contains(string(audit), private) {
			t.Errorf("audit exposed %q", private)
		}
	}
}

func TestReviewDraftDoesNotPermitReplacingActiveTool(t *testing.T) {
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
	startFixtureReview(t, s, child, scanner, policy, thread)
	sendReviewEntry(t, s, child)
	sendNotification(t, child, "item/started", `{"threadId":"thread-1","turnId":"review-turn","item":{"id":"inspect-command","type":"commandExecution","status":"inProgress"}}`)
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "started", "review-exit", reviewExitItem, "should not replace the tool")
	requireReviewDisconnect(t, s, DisconnectEventOrdering)
}

func TestReviewWithoutNativeResultFailsEvenIfTurnCompletes(t *testing.T) {
	for _, missing := range []string{reviewMissingResult, " \n"} {
		s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
		turn := startFixtureReview(t, s, child, scanner, policy, thread)
		sendReviewEntry(t, s, child)
		reviewItem(t, child, "started", "review-exit", reviewExitItem, missing)
		requireReviewSummary(t, s, "item_started")
		reviewItem(t, child, "completed", "review-exit", reviewExitItem, missing)
		requireReviewSummary(t, s, "item_completed")
		sendNotification(t, child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"review-turn","status":"completed","error":null}}`)
		event := nextEvent(t, s)
		if event.Summary != "turn_failed" || event.Correlation != turn.Correlation {
			t.Fatalf("missing native review %q projected %+v", missing, event)
		}
		if text, ok := s.CompletedTurnTextFor(turn.Correlation); ok || text != "" {
			t.Fatalf("missing native review projected private text %q", text)
		}
	}
}

func TestReviewTextIsUnavailableWhenCompletionCannotEnterQueue(t *testing.T) {
	activity := make(chan TransientActivity, 1)
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, func(value TransientActivity) {
		activity <- value
	})
	turn := startFixtureReview(t, s, child, scanner, policy, thread)
	sendReviewEntry(t, s, child)
	reviewItem(t, child, "started", "review-exit", reviewExitItem, "private final result")
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "completed", "review-exit", reviewExitItem, "private final result")
	requireReviewSummary(t, s, "item_completed")
	for len(s.events) < cap(s.events)-1 {
		s.events <- providersession.Event{}
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	published := make(chan DisconnectReason, 1)
	go func() {
		published <- s.handleNotificationContext(ctx, "turn/completed", json.RawMessage(
			`{"threadId":"thread-1","turn":{"id":"review-turn","status":"completed"}}`,
		))
	}()
	deadline := time.After(time.Second)
	for {
		s.mu.RLock()
		finishedTurn := s.lifecycle.lastFinishedTurn
		s.mu.RUnlock()
		if finishedTurn == turn.Correlation.InteractionID {
			break
		}
		select {
		case reason := <-published:
			t.Fatalf("completion returned before waiting for queue capacity: %s", reason)
		case <-deadline:
			t.Fatal("completion did not reach the full event queue")
		case <-time.After(time.Millisecond):
		}
	}
	if text, ok := s.CompletedTurnTextFor(turn.Correlation); ok || text != "" {
		t.Fatalf("unpublished completion exposed %q", text)
	}
	cancel()
	if reason := <-published; reason != DisconnectAuditFailure {
		t.Fatalf("blocked completion returned %s", reason)
	}

	for index := 0; index < cap(s.events)-1; index++ {
		<-s.events
	}
	requireReviewDisconnect(t, s, DisconnectAuditFailure)
	if len(activity) != 0 {
		t.Fatal("undeliverable review escaped through transient activity")
	}
	if text, ok := s.CompletedTurnTextFor(turn.Correlation); ok || text != "" {
		t.Fatalf("failed publication exposed %q", text)
	}
}

func TestReviewCancelsNativeTurnWithoutPublishingPlaceholder(t *testing.T) {
	activity := make(chan TransientActivity, 1)
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, func(value TransientActivity) {
		activity <- value
	})
	turn := startFixtureReview(t, s, child, scanner, policy, thread)
	checkReviewCancellation(t, s, child, scanner, turn, 6)
	if len(activity) != 0 {
		t.Fatal("an interrupted review projected a placeholder as assistant text")
	}
}

func checkReviewCancellation(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner,
	turn LifecycleReference, interruptID uint64,
) {
	t.Helper()
	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	cancelled := make(chan error, 1)
	go func() {
		cancelled <- s.Cancel(context.Background(), cancellationIntent(turn))
	}()
	sendReviewEntry(t, s, child)
	if protocolRequestID(client) != before {
		t.Fatal("Stop dispatched before Codex supplied the interrupt ID")
	}
	reviewNativeStart(t, child, "thread-1", "review-engine-turn")
	requireReviewSummary(t, s, "turn_started")
	requireReviewSummary(t, s, "cancellation_requested")
	params := requestParams(t, lifecycleRequest(t, scanner, "turn/interrupt", interruptID))
	expected := map[string]any{"threadId": "thread-1", "turnId": "review-engine-turn"}
	if !reflect.DeepEqual(params, expected) {
		t.Fatalf("interrupt was not scoped to the review: %#v", params)
	}
	const placeholder = reviewMissingResult
	reviewItem(t, child, "started", "review-exit", reviewExitItem, placeholder)
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "completed", "review-exit", reviewExitItem, placeholder)
	requireReviewSummary(t, s, "item_completed")
	acknowledgeInterrupt(t, child, interruptID, `{}`)
	if err := <-cancelled; err != nil {
		t.Fatal(err)
	}
	sendNotification(t, child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"review-turn","status":"interrupted"}}`)
	if event := nextEvent(t, s); event.State != providersession.StateCancelled || event.Correlation != turn.Correlation {
		t.Fatalf("review cancellation = %+v", event)
	}
	if text, ok := s.CompletedTurnText(); ok || text != "" {
		t.Fatal("an interrupted review returned an assistant result")
	}
}

func TestReviewStopTimesOutWithoutInterruptID(t *testing.T) {
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
	turn := startFixtureReview(t, s, child, scanner, policy, thread)
	sendReviewEntry(t, s, child)
	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	if err := s.Cancel(ctx, cancellationIntent(turn)); !errors.Is(err, ErrCancellationUnavailable) {
		t.Fatalf("no native start produced cancellation error %v", err)
	}
	if protocolRequestID(client) != before {
		t.Fatal("missing native alias produced an interrupt")
	}
	requireReviewDisconnect(t, s, DisconnectRequestDeadline)
}

func TestReviewRejectsUnscopedAndLateInterruptIDs(t *testing.T) {
	for _, fixture := range []struct {
		name   string
		thread string
		enter  bool
		prime  bool
		output bool
		reason DisconnectReason
	}{
		{"missing mode entry", "thread-1", false, false, false, DisconnectEventOrdering},
		{"wrong thread", "other-thread", true, false, false, DisconnectCorrelationMismatch},
		{"missing thread", "", true, false, false, DisconnectCorrelationMismatch},
		{"duplicate alias", "thread-1", true, true, false, DisconnectEventOrdering},
		{"late alias", "thread-1", true, false, true, DisconnectEventOrdering},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
			startFixtureReview(t, s, child, scanner, policy, thread)
			if fixture.enter {
				sendReviewEntry(t, s, child)
			}
			if fixture.prime {
				reviewNativeStart(t, child, "thread-1", "review-turn")
				requireReviewSummary(t, s, "turn_started")
			}
			if fixture.output {
				reviewItem(t, child, "started", "late-draft", "agentMessage", "")
				requireReviewSummary(t, s, "item_started")
				reviewItem(t, child, "completed", "late-draft", "agentMessage", "")
				requireReviewSummary(t, s, "item_completed")
			}
			reviewNativeStart(t, child, fixture.thread, "unexpected-engine-turn")
			requireReviewDisconnect(t, s, fixture.reason)
		})
	}
}

func TestReviewRejectsSuccessfulTerminalBeforeNativeExit(t *testing.T) {
	s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
	startFixtureReview(t, s, child, scanner, policy, thread)
	sendReviewEntry(t, s, child)
	sendNotification(t, child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"review-turn","status":"completed"}}`)
	requireReviewDisconnect(t, s, DisconnectEventOrdering)
}

func TestReviewRejectsDetachedAndAliasedReply(t *testing.T) {
	for _, fixture := range []struct {
		name   string
		reply  string
		reason DisconnectReason
	}{
		{"detached", reviewReply("other-thread"), DisconnectCorrelationMismatch},
		{"aliased", `{"reviewThreadId":"thread-1","ReviewThreadID":"other-thread","turn":{"id":"review-turn","status":"inProgress"}}`, DisconnectUnsupportedLifecycle},
		{"missing", `{"turn":{"id":"review-turn","status":"inProgress"}}`, DisconnectUnsupportedLifecycle},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			s, child, scanner, policy, thread := startReadOnlyReviewFixture(t, nil)
			started := make(chan error, 1)
			go func() {
				_, err := s.StartReviewWithClaim(context.Background(), thread, policy, ReviewTarget{Type: "uncommittedChanges"}, nil)
				started <- err
			}()
			_ = lifecycleRequest(t, scanner, "review/start", 5)
			acknowledgeInterrupt(t, child, 5, fixture.reply)
			if err := <-started; !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("review start returned %v", err)
			}
			requireReviewDisconnect(t, s, fixture.reason)
		})
	}
}

func TestReviewRejectsWritableThreadBeforeClaim(t *testing.T) {
	s, child, scanner := initializedReviewLifecycle(t, nil)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	_, err := s.StartReviewWithClaim(context.Background(), thread, policy, ReviewTarget{Type: "uncommittedChanges"}, func() error {
		t.Error("writable review reached its claim hook")
		return nil
	})
	if !errors.Is(err, ErrLifecycleRejected) || protocolRequestID(client) != before {
		t.Fatalf("writable review dispatched: %v", err)
	}
	requireReviewDisconnect(t, s, DisconnectPolicyMismatch)
}

func TestReviewModeItemsAreRejectedDuringOrdinaryTurn(t *testing.T) {
	s, child, _, _, _ := startEventTurn(t)
	sendNotification(t, child, "item/started", `{"threadId":"thread-1","turnId":"turn-1","item":{"id":"review-enter","type":"enteredReviewMode","review":"private instructions"}}`)
	requireReviewDisconnect(t, s, DisconnectEventOrdering)
}

type reviewStartResult struct {
	turn LifecycleReference
	err  error
}

func startReadOnlyReviewFixture(t *testing.T, sink func(TransientActivity)) (
	*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy, LifecycleReference,
) {
	t.Helper()
	s, child, scanner := initializedReviewLifecycle(t, sink)
	return startReadOnlyThreadFixture(t, s, child, scanner)
}

func startReadOnlyThreadFixture(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner) (
	*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy, LifecycleReference,
) {
	t.Helper()
	policy := selectReviewPolicyForTest(t, s, scanner, child)
	started := make(chan reviewStartResult, 1)
	go func() {
		thread, err := s.StartThread(context.Background(), policy)
		started <- reviewStartResult{thread, err}
	}()
	_ = lifecycleRequest(t, scanner, "thread/start", 4)
	reviewFixtureResponse(t, child, 4, map[string]any{
		"thread": map[string]any{"id": "thread-1", "cwd": policy.Workspace},
		"cwd":    policy.Workspace, "model": policy.Model, "modelProvider": policy.ModelProvider,
		"approvalPolicy": policy.ApprovalPolicy, "approvalsReviewer": policy.Reviewer,
		"sandbox": map[string]any{"type": "readOnly", "networkAccess": false},
	})
	result := <-started
	if result.err != nil {
		t.Fatal(result.err)
	}
	_ = nextEvent(t, s)
	return s, child, scanner, policy, result.turn
}

func selectReviewPolicyForTest(t *testing.T, s *Supervisor, scanner *bufio.Scanner, child *fakeChild) LifecyclePolicy {
	t.Helper()
	policy, err := AgentLifecyclePolicy(t.TempDir(), PinnedModel, PinnedReasoningEffort, true)
	if err != nil {
		t.Fatal(err)
	}
	selected := make(chan error, 1)
	go func() {
		_, err := s.SelectAgentPolicy(context.Background(), policy)
		selected <- err
	}()
	_ = lifecycleRequest(t, scanner, "config/read", 2)
	features := make(map[string]bool)
	for _, feature := range readOnlyDisabledFeatures {
		features[feature] = false
	}
	config := map[string]any{"approval_policy": "never", "sandbox_mode": "read-only", "web_search": "disabled", "features": features}
	reviewFixtureResponse(t, child, 2, map[string]any{"config": config})
	_ = lifecycleRequest(t, scanner, "model/list", 3)
	acknowledgeInterrupt(t, child, 3, modelCatalogFixture)
	if err := <-selected; err != nil {
		t.Fatal(err)
	}
	return policy
}

func initializedReviewLifecycle(t *testing.T, sink func(TransientActivity)) (*Supervisor, *fakeChild, *bufio.Scanner) {
	t.Helper()
	initialization := testInitialization()
	initialization.StableWire = true
	initialization.Review = true
	return initializedLifecycleWithActivity(t, initialization, sink)
}

func startFixtureReview(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner,
	policy LifecyclePolicy,
	thread LifecycleReference,
) LifecycleReference {
	t.Helper()
	started := make(chan reviewStartResult, 1)
	go func() {
		turn, err := s.StartReviewWithClaim(context.Background(), thread, policy, ReviewTarget{Type: "uncommittedChanges"}, nil)
		started <- reviewStartResult{turn, err}
	}()
	_ = lifecycleRequest(t, scanner, "review/start", 5)
	acknowledgeInterrupt(t, child, 5, reviewReply("thread-1"))
	result := <-started
	if result.err != nil {
		t.Fatal(result.err)
	}
	requireReviewSummary(t, s, "turn_started")
	return result.turn
}

func requireReviewSummary(t *testing.T, s *Supervisor, want string) {
	t.Helper()
	if event := nextEvent(t, s); event.Summary != want {
		t.Fatalf("review event = %+v, want %s", event, want)
	}
}

func requireReviewDisconnect(t *testing.T, s *Supervisor, reason DisconnectReason) {
	t.Helper()
	if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(reason) {
		t.Fatalf("disconnect event = %+v, want %s", event, reason)
	}
}

func reviewItem(t *testing.T, child *fakeChild, phase, id, kind, text string) {
	t.Helper()
	item := map[string]string{"id": id, "type": kind}
	if kind == "agentMessage" {
		item["text"] = text
	} else {
		item["review"] = text
	}
	sendStableFixture(t, child, "item/"+phase, map[string]any{
		"threadId": "thread-1", "turnId": "review-turn", "item": item,
	})
}

func sendReviewEntry(t *testing.T, s *Supervisor, child *fakeChild) {
	t.Helper()
	reviewItem(t, child, "started", "review-enter", reviewEnterItem, "scope")
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, child, "completed", "review-enter", reviewEnterItem, "scope")
	requireReviewSummary(t, s, "item_completed")
}

func reviewNativeStart(t *testing.T, child *fakeChild, threadID, turnID string) {
	t.Helper()
	sendStableFixture(t, child, "turn/started", map[string]any{
		"threadId": threadID, "turn": map[string]string{"id": turnID, "status": "inProgress"},
	})
}

func reviewFixtureResponse(t *testing.T, child *fakeChild, id uint64, result map[string]any) {
	t.Helper()
	raw, err := json.Marshal(result)
	if err != nil {
		t.Fatal(err)
	}
	acknowledgeInterrupt(t, child, id, string(raw))
}

func reviewReply(threadID string) string {
	type responseFixture struct {
		ReviewThreadID string          `json:"reviewThreadId"`
		Turn           json.RawMessage `json:"turn"`
	}
	raw, err := json.Marshal(responseFixture{
		ReviewThreadID: threadID,
		Turn:           json.RawMessage(`{"id":"review-turn","status":"inProgress","items":[{"type":"userMessage","id":"review-turn","content":[{"type":"text","text":"private instructions","text_elements":[]}]}],"itemsView":"notLoaded","error":null}`),
	})
	if err != nil {
		panic(err)
	}
	return string(raw)
}
