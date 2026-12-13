package appserversupervisor

import (
	"bufio"
	"context"
	"errors"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func waitForLifecycleCondition(t *testing.T, s *Supervisor, description string, condition func(lifecycleState) bool) {
	t.Helper()
	deadline := time.After(500 * time.Millisecond)
	for {
		s.mu.RLock()
		ready := condition(s.lifecycle)
		s.mu.RUnlock()
		if ready {
			return
		}
		select {
		case <-deadline:
			t.Fatalf("timed out waiting for %s", description)
		case <-time.After(time.Millisecond):
		}
	}
}

func startDeferredIdleFixture(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy, LifecycleReference, int) {
	t.Helper()
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)

	first := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "first-input")
		first <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-first; err != nil {
		t.Fatal(err)
	}
	_ = nextEvent(t, s)
	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":"active"}`)
	_ = nextEvent(t, s)
	sendNotification(t, child, "turn/started", `{"threadId":"thread-1","turn":{"id":"turn-1","status":"inProgress"}}`)
	_ = nextEvent(t, s)
	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":"idle"}`)
	waitForLifecycleCondition(t, s, "deferred idle", func(state lifecycleState) bool {
		return state.deferredIdle
	})

	// Saturate ordinary delivery until the next start is admitted. The extra
	// reserved slot belongs to terminal disconnect events.
	filler := cap(s.events) - 1
	for index := 0; index < filler; index++ {
		s.events <- providersession.Event{}
	}
	sendNotification(t, child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"turn-1","status":"completed"}}`)
	waitForLifecycleCondition(t, s, "first terminal commit", func(state lifecycleState) bool {
		return state.lastFinishedTurn == "turn-1"
	})

	return s, child, scanner, policy, thread, filler
}

func TestDeferredIdleDoesNotDisconnectNewlyAdmittedTurn(t *testing.T) {
	s, child, scanner, policy, thread, filler := startDeferredIdleFixture(t)
	second := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "second-input")
		second <- err
	}()
	waitForLifecycleCondition(t, s, "second turn admission", func(state lifecycleState) bool {
		return state.startPending
	})
	_ = lifecycleRequest(t, scanner, "turn/start", 4)
	for index := 0; index < filler; index++ {
		<-s.Events()
	}
	if event := nextEvent(t, s); event.Summary != "turn_completed" {
		t.Fatalf("first terminal = %+v", event)
	}
	_, _ = child.stdoutW.Write([]byte(response(4, `{"turn":{"id":"turn-2","status":"inProgress"}}`)))
	if err := <-second; err != nil {
		t.Fatalf("second turn did not survive superseded idle: %v", err)
	}
	if event := nextEvent(t, s); event.Summary != "turn_started" || event.Correlation.InteractionID != "turn-2" {
		t.Fatalf("second start preceded by stale idle or disconnect: %+v", event)
	}
}

func TestDeferredIdleIsPublishedOnceAfterNewStartClaimIsRejected(t *testing.T) {
	s, child, _, policy, thread, filler := startDeferredIdleFixture(t)
	entered := make(chan struct{})
	release := make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	rejected := make(chan error, 1)
	go func() {
		_, err := s.StartPromptTurnWithClaim(context.Background(), thread, policy, "next-input", func() error {
			close(entered)
			<-release
			return ErrClaimRejected
		})
		rejected <- err
	}()
	select {
	case <-entered:
	case <-time.After(500 * time.Millisecond):
		t.Fatal("second turn did not reach claim validation")
	}
	for index := 0; index < filler; index++ {
		<-s.Events()
	}
	terminal := nextEvent(t, s)
	if terminal.Summary != "turn_completed" {
		t.Fatalf("first terminal = %+v", terminal)
	}
	close(release)
	if err := <-rejected; !errors.Is(err, ErrClaimRejected) {
		t.Fatalf("second start rejection = %v", err)
	}
	if idle := nextEvent(t, s); idle.Summary != "thread_idle" || idle.Sequence != terminal.Sequence+1 {
		t.Fatalf("deferred idle = %+v, expected cursor after %+v", idle, terminal)
	}
	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":"idle"}`)
	sendNotification(t, child, "thread/status/changed", `{"threadId":"thread-1","status":"active"}`)
	if event := nextEvent(t, s); event.Summary != "thread_active" {
		t.Fatalf("duplicate idle or disconnect before the next active status: %+v", event)
	}
}
