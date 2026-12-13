package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func testLifecyclePolicy(t *testing.T) LifecyclePolicy {
	t.Helper()
	workspace := filepath.Join(t.TempDir(), "workspace")
	return LifecyclePolicy{Workspace: workspace, WritableRoots: []string{workspace}, Sandbox: providerSandboxWorkspaceWrite, ApprovalPolicy: providerApprovalPolicyUntrusted, Reviewer: providerApprovalsReviewerUser, Model: PinnedModel, ReasoningEffort: PinnedReasoningEffort, ModelProvider: "openai"}
}

func initializedUnselectedLifecycle(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy) {
	t.Helper()
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	cleanupLifecycleFixture(t, s, child)
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	return s, child, bufio.NewScanner(child.stdinR), testLifecyclePolicy(t)
}

func cleanupLifecycleFixture(t *testing.T, s *Supervisor, child *fakeChild) {
	t.Helper()
	t.Cleanup(func() {
		child.exit(nil)
		_ = child.stdoutW.Close()
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = s.Shutdown(ctx)
		_ = child.stdinR.Close()
	})
}

func initializedSelectedLifecycle(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy) {
	t.Helper()
	s, child, scanner, _ := initializedUnselectedLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", NativePolicySelection{}, CapabilitySelection{})
	return s, child, scanner, policy
}

func initializedLifecycle(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy) {
	t.Helper()
	return initializedSelectedLifecycle(t)
}

func initializedAutoReviewLifecycle(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy) {
	t.Helper()
	s, child, scanner, _ := initializedUnselectedLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", NativePolicySelection{
		ApprovalRef:              nativeAutoReviewPolicyRef,
		ApprovalSessionConfirmed: true,
		SandboxRef:               workspaceWritePolicyRef,
	}, CapabilitySelection{})
	return s, child, scanner, policy
}

func selectLifecyclePolicyForTest(t *testing.T, s *Supervisor, model, reasoning string, nativeSelection NativePolicySelection, capabilitySelection CapabilitySelection) LifecyclePolicy {
	t.Helper()
	modelCatalog, reason := projectModelReasoningCatalog([]byte(modelCatalogFixture))
	if reason != "" {
		t.Fatal(reason)
	}
	s.mu.Lock()
	storedModelCatalog := cloneModelReasoningCatalog(modelCatalog)
	s.modelCatalog = &storedModelCatalog
	s.mu.Unlock()
	if _, err := s.SelectModelReasoning(providersession.ModelReasoningSelection{CatalogRef: modelCatalog.CatalogRef, ModelRef: model, ReasoningRef: reasoning}); err != nil {
		t.Fatal(err)
	}
	nativeCatalog, err := s.ProjectNativePolicies(nativePolicyFixture())
	if err != nil {
		t.Fatal(err)
	}
	if nativeSelection.ApprovalRef == "" {
		nativeSelection.ApprovalRef = humanReviewPolicyRef
	}
	if nativeSelection.SandboxRef == "" {
		nativeSelection.SandboxRef = workspaceWritePolicyRef
	}
	nativeSelection.CatalogRef = nativeCatalog.CatalogRef
	if _, err := s.SelectNativePolicies(nativeSelection); err != nil {
		t.Fatal(err)
	}
	capabilityCatalog, err := s.ProjectCapabilities(capabilityFixture())
	if err != nil {
		t.Fatal(err)
	}
	capabilitySelection.CatalogRef = capabilityCatalog.CatalogRef
	if _, err := s.SelectCapabilities(capabilitySelection); err != nil {
		t.Fatal(err)
	}
	policy := testLifecyclePolicy(t)
	policy.Model, policy.ReasoningEffort = model, reasoning
	if nativeSelection.ApprovalRef == nativeAutoReviewPolicyRef {
		policy.Reviewer = providerApprovalsReviewerAuto
		policy.AutoReview = true
	}
	return policy
}

func requireLifecycleClient(t *testing.T, s *Supervisor) *protocolClient {
	t.Helper()
	client, ready := s.lifecycleReady()
	if !ready {
		t.Fatal("the fixture lost its initialized protocol client")
	}
	return client
}

func cancelWhileWaitingForWriter(t *testing.T, s *Supervisor, operation func(context.Context) error) error {
	t.Helper()
	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	client.writer <- struct{}{}
	defer func() { <-client.writer }()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- operation(ctx) }()

	until := time.After(500 * time.Millisecond)
	for protocolRequestID(client) == before {
		select {
		case <-until:
			t.Fatal("operation did not reach the protocol writer")
		case <-time.After(time.Millisecond):
		}
	}
	cancel()
	select {
	case err := <-result:
		if live := requireLifecycleClient(t, s); live != client {
			t.Fatal("cancelled request replaced its live protocol client")
		}
		return err
	case <-time.After(250 * time.Millisecond):
		t.Fatal("a queued request did not return on cancellation")
		return nil
	}
}

func protocolRequestID(client *protocolClient) uint64 {
	client.mu.Lock()
	defer client.mu.Unlock()
	return client.nextID
}

func lifecycleRequest(t *testing.T, scanner *bufio.Scanner, wantMethod string, wantID uint64) map[string]any {
	t.Helper()
	if !scanner.Scan() {
		t.Fatalf("expected %s request", wantMethod)
	}
	var request map[string]any
	if err := json.Unmarshal(scanner.Bytes(), &request); err != nil {
		t.Fatal(err)
	}
	if request["method"] != wantMethod || request["id"] != float64(wantID) {
		t.Fatalf("request = %#v, want %s/%d", request, wantMethod, wantID)
	}
	return request
}

func requestParams(t *testing.T, request map[string]any) map[string]any {
	t.Helper()
	params, ok := request["params"].(map[string]any)
	if !ok {
		t.Fatalf("request has no parameters: %#v", request)
	}
	return params
}

func assertSelectedPolicy(t *testing.T, request map[string]any, policy LifecyclePolicy) {
	t.Helper()
	params := requestParams(t, request)
	if params["cwd"] != policy.Workspace || params["sandbox"] != providerSandboxWorkspaceWrite || params["approvalPolicy"] != policy.ApprovalPolicy || params["approvalsReviewer"] != policy.Reviewer || params["model"] != policy.Model || params["effort"] != policy.ReasoningEffort || params["modelProvider"] != "openai" {
		t.Fatalf("request does not retain the exact selected policy: %#v", request)
	}
	sandbox, ok := params["sandboxPolicy"].(map[string]any)
	if !ok || sandbox["type"] != providerSandboxTypeWorkspaceWrite || sandbox["networkAccess"] != false {
		t.Fatalf("sandbox policy = %#v", request["sandboxPolicy"])
	}
	roots, ok := sandbox["writableRoots"].([]any)
	if !ok || len(roots) != 1 || roots[0] != policy.Workspace {
		t.Fatalf("writable roots = %#v", sandbox["writableRoots"])
	}
}

func startThreadForTest(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner, policy LifecyclePolicy) LifecycleReference {
	t.Helper()
	s.mu.RLock()
	selected := s.modelCatalog != nil && s.nativePolicyCatalog != nil && s.capabilityCatalog != nil && s.effectivePolicy != nil && s.nativePoliciesSelected && s.capabilitiesSelected
	s.mu.RUnlock()
	if !selected {
		_ = selectLifecyclePolicyForTest(t, s, policy.Model, policy.ReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	}
	done := make(chan struct {
		ref LifecycleReference
		err error
	}, 1)
	go func() {
		ref, err := s.StartThread(context.Background(), policy)
		done <- struct {
			ref LifecycleReference
			err error
		}{ref, err}
	}()
	request := lifecycleRequest(t, scanner, "thread/start", 2)
	assertSelectedPolicy(t, request, policy)
	_, _ = child.stdoutW.Write([]byte(response(2, `{"thread":{"id":"thread-1"}}`)))
	result := <-done
	if result.err != nil {
		t.Fatal(result.err)
	}
	return result.ref
}

func startDriftFixtureTurn(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner, thread LifecycleReference, policy LifecyclePolicy) LifecycleReference {
	t.Helper()
	done := make(chan LifecycleReference, 1)
	failures := make(chan error, 1)
	go func() {
		turn, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		done <- turn
		failures <- err
	}()
	request := lifecycleRequest(t, scanner, "turn/start", 3)
	assertSelectedPolicy(t, request, policy)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-failures; err != nil {
		t.Fatal(err)
	}
	return <-done
}

func initializedStableLifecycle(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner) {
	t.Helper()
	return initializedStableLifecycleWithActivity(t, nil)
}

func initializedStableLifecycleWithActivity(t *testing.T, sink func(TransientActivity)) (*Supervisor, *fakeChild, *bufio.Scanner) {
	t.Helper()
	initialization := testInitialization()
	initialization.StableWire = true
	return initializedLifecycleWithActivity(t, initialization, sink)
}

func initializedLifecycleWithActivity(t *testing.T, initialization InitializationConfig, sink func(TransientActivity)) (*Supervisor, *fakeChild, *bufio.Scanner) {
	t.Helper()
	child := newFakeChild()
	launcher := fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}
	s, err := New(providersession.SessionRef{Provider: "test", SessionID: "session"}, launcher, testDeadlines(), initialization)
	if err != nil {
		t.Fatal(err)
	}
	cleanupLifecycleFixture(t, s, child)
	if sink != nil {
		if err := s.SetActivitySink(sink); err != nil {
			t.Fatal(err)
		}
	}
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	return s, child, bufio.NewScanner(child.stdinR)
}

func stableThreadReply(t *testing.T, policy LifecyclePolicy, model string) string {
	t.Helper()
	sandbox := map[string]any{
		"type": providerSandboxTypeWorkspaceWrite, "networkAccess": false, "writableRoots": policy.WritableRoots,
		"excludeSlashTmp": true, "excludeTmpdirEnvVar": true,
	}
	raw, err := json.Marshal(map[string]any{
		"thread": map[string]any{"id": "thread-1", "cwd": policy.Workspace},
		"cwd":    policy.Workspace, "model": model, "modelProvider": policy.ModelProvider,
		"approvalPolicy": policy.ApprovalPolicy, "approvalsReviewer": policy.Reviewer, "sandbox": sandbox,
	})
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func startStableFixtureThread(t *testing.T, s *Supervisor, child *fakeChild, scanner *bufio.Scanner, policy LifecyclePolicy) LifecycleReference {
	t.Helper()
	started := make(chan LifecycleReference, 1)
	failures := make(chan error, 1)
	go func() {
		thread, err := s.StartThread(context.Background(), policy)
		started <- thread
		failures <- err
	}()
	_ = lifecycleRequest(t, scanner, "thread/start", 2)
	_, _ = child.stdoutW.Write([]byte(response(2, stableThreadReply(t, policy, policy.Model))))
	if err := <-failures; err != nil {
		t.Fatal(err)
	}
	return <-started
}

func TestTurnStartPublishesRunningAfterCancellation(t *testing.T) {
	tests := []struct {
		state providersession.State
		kind  providersession.EventKind
	}{
		{providersession.StateCancelled, providersession.EventStateChanged},
		{providersession.StateRunning, providersession.EventProgress},
	}
	for _, test := range tests {
		t.Run(string(test.state), func(t *testing.T) {
			s, child, scanner, policy := initializedSelectedLifecycle(t)
			thread := startThreadForTest(t, s, child, scanner, policy)
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}

			s.mu.Lock()
			s.state = test.state
			s.mu.Unlock()
			turn := startDriftFixtureTurn(t, s, child, scanner, thread, policy)
			event := nextEvent(t, s)
			if event.Kind != test.kind || event.Summary != "turn_started" || s.State() != providersession.StateRunning {
				t.Fatalf("turn start after %s = %+v, supervisor state %s", test.state, event, s.State())
			}
			if test.kind == providersession.EventStateChanged && event.State != providersession.StateRunning {
				t.Fatalf("running transition = %+v", event)
			}
			if test.kind == providersession.EventProgress && event.Correlation != turn.Correlation {
				t.Fatalf("turn progress = %+v", event)
			}
		})
	}
}

func TestTurnClaimRejectionLeavesConnectedIdleThread(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	result, err := s.StartPromptTurnWithClaim(context.Background(), thread, policy, "local prompt", func() error {
		return errors.New("private claim diagnostic")
	})
	if result != (LifecycleReference{}) || err != ErrClaimRejected {
		t.Fatalf("claim failure returned reference %+v, error %v", result, err)
	}
	if s.State() != providersession.StateReady {
		t.Fatalf("claim rejection closed the connected thread: %s", s.State())
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	if s.lifecycle.startPending || s.lifecycle.active || s.lifecycle.threadID != thread.Session.SessionID {
		t.Fatalf("claim rejection altered accepted thread state: %+v", s.lifecycle)
	}
}

func TestWaitingForLifecycleLaneHonorsCallerDeadline(t *testing.T) {
	s, _, _, policy := initializedSelectedLifecycle(t)
	s.lifecycleMu.Lock()
	defer s.lifecycleMu.Unlock()

	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := s.StartThread(ctx, policy)
		done <- err
	}()

	select {
	case err := <-done:
		if !errors.Is(err, ErrLifecycleUnavailable) {
			t.Fatalf("queued turn start error = %v", err)
		}
	case <-time.After(250 * time.Millisecond):
		t.Fatal("the lifecycle waiter did not return by its deadline")
	}
	if after := protocolRequestID(client); after != before {
		t.Fatalf("cancelled waiter sent a request: %d -> %d", before, after)
	}
	if s.State() != providersession.StateReady {
		t.Fatalf("cancelled waiter disconnected the lane owner: %s", s.State())
	}
}

func TestTurnStartedDeliveryObservesCallerCancellation(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	// Fill the queue without an event consumer, so accepting the transport
	// reply can reach the publication boundary but cannot deliver its event.
	for len(s.events) < cap(s.events) {
		s.events <- providersession.Event{}
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		turn, err := s.StartTurn(ctx, thread, policy, "turn-input-1")
		if turn != (LifecycleReference{}) {
			err = errors.New("undelivered turn start returned a reference")
		}
		done <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	deadline := time.After(500 * time.Millisecond)
	for s.State() != providersession.StateRunning {
		select {
		case <-deadline:
			t.Fatal("turn start did not reach publication")
		case <-time.After(time.Millisecond):
		}
	}
	cancel()

	select {
	case err := <-done:
		if !errors.Is(err, ErrLifecycleUnavailable) {
			t.Fatalf("blocked turn start error = %v", err)
		}
	case <-time.After(250 * time.Millisecond):
		t.Fatal("blocked publication ignored caller cancellation")
	}
	if s.State() != providersession.StateDisconnected {
		t.Fatalf("undelivered turn state = %s", s.State())
	}
}

func TestStableResumeUsesVerifiedPolicyAndReadUsesMetadataOnly(t *testing.T) {
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	failures := make(chan error, 1)

	go func() {
		_, err := s.ReadThread(context.Background(), thread, policy)
		failures <- err
	}()
	read := requestParams(t, lifecycleRequest(t, scanner, "thread/read", 3))
	if len(read) != 2 || read["threadId"] != thread.Session.SessionID || read["includeTurns"] != false {
		t.Fatalf("metadata read params = %#v", read)
	}
	_, _ = child.stdoutW.Write([]byte(response(3, `{"thread":{"id":"thread-1"}}`)))
	if err := <-failures; err != nil {
		t.Fatal(err)
	}

	go func() {
		_, err := s.ResumeThread(context.Background(), thread, policy)
		failures <- err
	}()
	resume := requestParams(t, lifecycleRequest(t, scanner, "thread/resume", 4))
	if resume["threadId"] != thread.Session.SessionID || resume["model"] != policy.Model ||
		resume["sandbox"] != policy.Sandbox || resume["cwd"] != policy.Workspace {
		t.Fatalf("resume params = %#v", resume)
	}
	if _, exists := resume["includeTurns"]; exists {
		t.Fatalf("resume sent read-only metadata option: %#v", resume)
	}
	_, _ = child.stdoutW.Write([]byte(response(4, stableThreadReply(t, policy, "other-model"))))
	if err := <-failures; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("resume error = %v", err)
	}
	requireDisconnected(t, s, DisconnectPolicyMismatch)
}

func TestStableSteerRejectsRerouteWithMatchingTurnID(t *testing.T) {
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	turnResult := make(chan LifecycleReference, 1)
	failures := make(chan error, 1)
	go func() {
		turn, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		turnResult <- turn
		failures <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-failures; err != nil {
		t.Fatal(err)
	}
	turn := <-turnResult

	go func() { failures <- s.SteerTurn(context.Background(), turn, policy, "turn-input-2") }()
	steer := requestParams(t, lifecycleRequest(t, scanner, "turn/steer", 4))
	if steer["expectedTurnId"] != turn.Correlation.InteractionID {
		t.Fatalf("steer params = %#v", steer)
	}
	_, _ = child.stdoutW.Write([]byte(response(4, `{"turnId":"turn-1","modelRerouted":true}`)))
	if err := <-failures; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("steer error = %v", err)
	}
	if event := nextEvent(t, s); event.State != providersession.StateReady {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != providersession.StateRunning {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectModelRerouted) {
		t.Fatalf("reroute event = %+v", event)
	}
}

func TestStartThreadCannotCommitReplyAfterLosingConnection(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	done := make(chan LifecycleReference, 1)
	failures := make(chan error, 1)
	go func() {
		thread, err := s.StartThread(context.Background(), policy)
		done <- thread
		failures <- err
	}()
	_ = lifecycleRequest(t, scanner, "thread/start", 2)
	s.mu.Lock()
	s.client = nil
	s.mu.Unlock()
	_, _ = child.stdoutW.Write([]byte(response(2, `{"thread":{"id":"late-thread"}}`)))
	if err := <-failures; !errors.Is(err, ErrLifecycleUnavailable) {
		t.Fatalf("late thread error = %v", err)
	}
	if thread := <-done; thread != (LifecycleReference{}) {
		t.Fatalf("late thread reference = %+v", thread)
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	if s.lifecycle.threadID != "" || s.session.SessionID != "session" {
		t.Fatalf("late reply committed thread %q, session %+v", s.lifecycle.threadID, s.session)
	}
}

func TestStartTurnRejectsMismatchedThreadReply(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	done := make(chan error, 1)
	go func() {
		turn, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		if turn != (LifecycleReference{}) {
			err = errors.New("mismatched reply returned a turn reference")
		}
		done <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"thread":{"id":"other-thread"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-done; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("turn start error = %v", err)
	}
	requireDisconnected(t, s, DisconnectCorrelationMismatch)
}

func TestLifecycleInitializedThreadReadResumeTurnAndSteer(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	for _, operation := range []struct {
		method string
		call   func() (LifecycleReference, error)
	}{
		{"thread/read", func() (LifecycleReference, error) { return s.ReadThread(context.Background(), thread, policy) }},
		{"thread/resume", func() (LifecycleReference, error) { return s.ResumeThread(context.Background(), thread, policy) }},
	} {
		done := make(chan error, 1)
		go func() { _, err := operation.call(); done <- err }()
		request := lifecycleRequest(t, scanner, operation.method, map[string]uint64{"thread/read": 3, "thread/resume": 4}[operation.method])
		assertSelectedPolicy(t, request, policy)
		params := requestParams(t, request)
		if params["threadId"] != "thread-1" || params["includeTurns"] != false {
			t.Fatalf("thread lifecycle params = %#v", request)
		}
		_, _ = child.stdoutW.Write([]byte(response(map[string]uint64{"thread/read": 3, "thread/resume": 4}[operation.method], `{"thread":{"id":"thread-1"}}`)))
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	turnDone := make(chan struct {
		ref LifecycleReference
		err error
	}, 1)
	go func() {
		ref, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		turnDone <- struct {
			ref LifecycleReference
			err error
		}{ref, err}
	}()
	turnRequest := lifecycleRequest(t, scanner, "turn/start", 5)
	assertSelectedPolicy(t, turnRequest, policy)
	if requestParams(t, turnRequest)["threadId"] != "thread-1" {
		t.Fatalf("turn request = %#v", turnRequest)
	}
	_, _ = child.stdoutW.Write([]byte(response(5, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	turn := <-turnDone
	if turn.err != nil || turn.ref.Session.SessionID != "thread-1" || turn.ref.Correlation.InteractionID != "turn-1" {
		t.Fatalf("turn projection = %+v, err=%v", turn.ref, turn.err)
	}
	steerDone := make(chan error, 1)
	go func() { steerDone <- s.SteerTurn(context.Background(), turn.ref, policy, "turn-input-2") }()
	steerRequest := lifecycleRequest(t, scanner, "turn/steer", 6)
	assertSelectedPolicy(t, steerRequest, policy)
	if requestParams(t, steerRequest)["threadId"] != "thread-1" || requestParams(t, steerRequest)["turnId"] != "turn-1" {
		t.Fatalf("steer request = %#v", steerRequest)
	}
	_, _ = child.stdoutW.Write([]byte(response(6, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-steerDone; err != nil {
		t.Fatal(err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatalf("initial event = %+v", event)
	}
	if event := nextEvent(t, s); event.State != "running" || event.Summary != "turn_started" {
		t.Fatalf("turn event = %+v", event)
	}
}

func TestCAS14LifecycleDispatchesExactNativeAutoReviewWithIndependentWorkspaceWriteSandbox(t *testing.T) {
	s, child, scanner, policy := initializedAutoReviewLifecycle(t)
	if policy.ApprovalPolicy != providerApprovalPolicyUntrusted || policy.Reviewer != providerApprovalsReviewerAuto || !policy.AutoReview {
		t.Fatalf("native automatic-review caller policy = %+v", policy)
	}
	thread := startThreadForTest(t, s, child, scanner, policy)

	for _, operation := range []struct {
		method string
		id     uint64
		call   func() (LifecycleReference, error)
	}{
		{"thread/read", 3, func() (LifecycleReference, error) { return s.ReadThread(context.Background(), thread, policy) }},
		{"thread/resume", 4, func() (LifecycleReference, error) { return s.ResumeThread(context.Background(), thread, policy) }},
	} {
		done := make(chan error, 1)
		go func() { _, err := operation.call(); done <- err }()
		request := lifecycleRequest(t, scanner, operation.method, operation.id)
		assertSelectedPolicy(t, request, policy)
		_, _ = child.stdoutW.Write([]byte(response(operation.id, `{"thread":{"id":"thread-1"}}`)))
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}

	turnDone := make(chan struct {
		ref LifecycleReference
		err error
	}, 1)
	go func() {
		ref, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		turnDone <- struct {
			ref LifecycleReference
			err error
		}{ref, err}
	}()
	turnRequest := lifecycleRequest(t, scanner, "turn/start", 5)
	assertSelectedPolicy(t, turnRequest, policy)
	_, _ = child.stdoutW.Write([]byte(response(5, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	turn := <-turnDone
	if turn.err != nil {
		t.Fatal(turn.err)
	}

	steerDone := make(chan error, 1)
	go func() { steerDone <- s.SteerTurn(context.Background(), turn.ref, policy, "turn-input-2") }()
	steerRequest := lifecycleRequest(t, scanner, "turn/steer", 6)
	assertSelectedPolicy(t, steerRequest, policy)
	_, _ = child.stdoutW.Write([]byte(response(6, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-steerDone; err != nil {
		t.Fatal(err)
	}
}

func TestLifecycleRejectsStaleAndDuplicateTurnReferences(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	stale := thread
	stale.Correlation.ConnectionID = "stale"
	if _, err := s.ReadThread(context.Background(), stale, policy); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("stale read error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatalf("ready event = %+v", event)
	}
	if event := nextEvent(t, s); event.State != "disconnected" || event.Summary != string(DisconnectLifecycleRejected) {
		t.Fatalf("stale event = %+v", event)
	}

	s, child, scanner, policy = initializedSelectedLifecycle(t)
	thread = startThreadForTest(t, s, child, scanner, policy)
	stale = thread
	stale.Correlation.ProcessIncarnationID = "stale"
	if _, err := s.ResumeThread(context.Background(), stale, policy); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("stale resume error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatalf("ready event = %+v", event)
	}
	if event := nextEvent(t, s); event.State != "disconnected" || event.Summary != string(DisconnectLifecycleRejected) {
		t.Fatalf("stale resume event = %+v", event)
	}

	s, child, scanner, policy = initializedSelectedLifecycle(t)
	thread = startThreadForTest(t, s, child, scanner, policy)
	first := make(chan error, 1)
	go func() { _, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1"); first <- err }()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	second := make(chan error, 1)
	go func() { _, err := s.StartTurn(context.Background(), thread, policy, "turn-input-2"); second <- err }()
	_, _ = child.stdoutW.Write([]byte(response(3, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-first; err != nil {
		t.Fatal(err)
	}
	if err := <-second; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("duplicate turn error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatalf("ready event = %+v", event)
	}
	if event := nextEvent(t, s); event.State != "running" {
		t.Fatalf("running event = %+v", event)
	}
	if event := nextEvent(t, s); event.State != "disconnected" {
		t.Fatalf("duplicate event = %+v", event)
	}
}

func TestLifecycleSteerRejectsNonSteerableAndBadResponse(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	done := make(chan struct {
		ref LifecycleReference
		err error
	}, 1)
	go func() {
		ref, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		done <- struct {
			ref LifecycleReference
			err error
		}{ref, err}
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	turn := <-done
	if turn.err != nil {
		t.Fatal(turn.err)
	}
	s.mu.Lock()
	s.lifecycle.steerable = false
	s.mu.Unlock()
	if err := s.SteerTurn(context.Background(), turn.ref, policy, "turn-input-2"); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("non-steerable error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != "running" {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != "disconnected" {
		t.Fatal(event)
	}
}

// requestDeadline lets the fixture expire a request after observing its frame.
type requestDeadline struct {
	context.Context
	elapsed <-chan struct{}
}

func (c requestDeadline) Done() <-chan struct{} { return c.elapsed }

func (c requestDeadline) Err() error {
	select {
	case <-c.elapsed:
		return context.DeadlineExceeded
	default:
		return nil
	}
}

func TestLifecycleProtocolAndDeadlineFailuresFailClosed(t *testing.T) {
	for name, fixture := range map[string]struct {
		frame  string
		reason DisconnectReason
	}{
		"malformed":      {"not-json\n", DisconnectMalformedEnvelope},
		"provider_error": {`{"jsonrpc":"2.0","id":2,"error":{"message":"private"}}` + "\n", DisconnectProviderError},
		"id_mismatch":    {response(3, `{"thread":{"id":"thread-1"}}`), DisconnectCorrelationMismatch},
		"invalid_shape":  {response(2, `{"thread":{"id":"bad id"}}`), DisconnectUnsupportedLifecycle},
		"reroute":        {response(2, `{"thread":{"id":"thread-1"},"modelRerouted":true}`), DisconnectModelRerouted},
	} {
		t.Run(name, func(t *testing.T) {
			s, child, scanner, policy := initializedSelectedLifecycle(t)
			done := make(chan error, 1)
			go func() { _, err := s.StartThread(context.Background(), policy); done <- err }()
			_ = lifecycleRequest(t, scanner, "thread/start", 2)
			_, _ = child.stdoutW.Write([]byte(fixture.frame))
			if err := <-done; err == nil {
				t.Fatal("expected lifecycle failure")
			}
			_ = nextEvent(t, s)
			event := nextEvent(t, s)
			if event.State != "disconnected" || event.Summary != string(fixture.reason) {
				t.Fatalf("event = %+v", event)
			}
		})
	}
	t.Run("deadline", func(t *testing.T) {
		s, _, scanner, policy := initializedSelectedLifecycle(t)
		elapsed := make(chan struct{})
		ctx := requestDeadline{Context: context.Background(), elapsed: elapsed}
		done := make(chan error, 1)
		go func() { _, err := s.StartThread(ctx, policy); done <- err }()
		_ = lifecycleRequest(t, scanner, "thread/start", 2)
		close(elapsed)
		if err := <-done; err == nil {
			t.Fatal("expected deadline")
		}
		_ = nextEvent(t, s)
		event := nextEvent(t, s)
		if event.Summary != string(DisconnectRequestDeadline) {
			t.Fatalf("event = %+v", event)
		}
	})
}

func TestLifecycleCancellationBeforeDispatchKeepsSession(t *testing.T) {
	t.Run("start thread", func(t *testing.T) {
		s, _, _, policy := initializedSelectedLifecycle(t)
		err := cancelWhileWaitingForWriter(t, s, func(ctx context.Context) error {
			_, err := s.StartThread(ctx, policy)
			return err
		})
		if !errors.Is(err, ErrClaimRejected) || !errors.Is(err, context.Canceled) {
			t.Fatalf("start thread cancellation = %v", err)
		}
	})
	for _, method := range []string{"read", "resume"} {
		t.Run(method, func(t *testing.T) {
			s, child, scanner, policy := initializedSelectedLifecycle(t)
			thread := startThreadForTest(t, s, child, scanner, policy)
			err := cancelWhileWaitingForWriter(t, s, func(ctx context.Context) error {
				if method == "read" {
					_, err := s.ReadThread(ctx, thread, policy)
					return err
				}
				_, err := s.ResumeThread(ctx, thread, policy)
				return err
			})
			if !errors.Is(err, ErrClaimRejected) || !errors.Is(err, context.Canceled) {
				t.Fatalf("%s cancellation = %v", method, err)
			}
		})
	}
	t.Run("steer", func(t *testing.T) {
		s, _, _, policy, turn := startEventTurn(t)
		err := cancelWhileWaitingForWriter(t, s, func(ctx context.Context) error {
			return s.SteerTurn(ctx, turn, policy, "fixture-input")
		})
		if !errors.Is(err, ErrClaimRejected) || !errors.Is(err, context.Canceled) {
			t.Fatalf("steer cancellation = %v", err)
		}
		if s.State() != providersession.StateRunning {
			t.Fatalf("cancelled steer terminated the active turn: %s", s.State())
		}
	})
}

func TestTurnLifecycleStateIsRejected(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	done := make(chan error, 1)
	go func() { _, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1"); done <- err }()
	_ = lifecycleRequest(t, scanner, "turn/start", 3)
	_, _ = child.stdoutW.Write([]byte(response(3, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"completed"}}`)))
	if err := <-done; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("turn lifecycle-state error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.Summary != string(DisconnectUnsupportedLifecycle) {
		t.Fatal(event)
	}
}

func TestLifecyclePolicyAndTransportGate(t *testing.T) {
	policy := testLifecyclePolicy(t)
	for name, mutate := range map[string]func(*LifecyclePolicy){
		"full_access": func(p *LifecyclePolicy) { p.FullAccess = true }, "shell": func(p *LifecyclePolicy) { p.AllowShell = true },
		"auto_review_without_mapping": func(p *LifecyclePolicy) { p.AutoReview = true }, "network": func(p *LifecyclePolicy) { p.NetworkEnabled = true },
		"no_roots": func(p *LifecyclePolicy) { p.WritableRoots = nil }, "model": func(p *LifecyclePolicy) { p.Model = "unsafe model" },
		"effort": func(p *LifecyclePolicy) { p.ReasoningEffort = "" }, "fallback": func(p *LifecyclePolicy) { p.FallbackModel = "other" },
	} {
		t.Run(name, func(t *testing.T) {
			candidate := policy
			mutate(&candidate)
			if candidate.validate() == nil {
				t.Fatal("unsafe policy was accepted")
			}
		})
	}
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	changed := policy
	changed.Workspace = filepath.Join(t.TempDir(), "other-workspace")
	changed.WritableRoots = []string{changed.Workspace}
	if _, err := s.ReadThread(context.Background(), thread, changed); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("changed policy error = %v", err)
	}
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.Summary != string(DisconnectPolicyMismatch) {
		t.Fatal(event)
	}

	s, child, _, policy = initializedSelectedLifecycle(t)
	child.exit(errors.New("lost"))
	if event := nextEvent(t, s); event.State != "ready" {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != "disconnected" {
		t.Fatal(event)
	}
	if _, err := s.StartThread(context.Background(), policy); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("post-loss lifecycle error = %v", err)
	}
}

func TestCAS14LifecycleRequiresCompletePinnedSelectionsBeforeRequest(t *testing.T) {
	s, _, _, policy := initializedUnselectedLifecycle(t)
	client := requireLifecycleClient(t, s)
	before := protocolRequestID(client)
	if _, err := s.StartThread(context.Background(), policy); !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("missing selection error = %v", err)
	}
	if after := protocolRequestID(client); after != before {
		t.Fatalf("lifecycle request was sent before selection: request id %d -> %d", before, after)
	}
	if event := nextEvent(t, s); event.State != providersession.StateReady {
		t.Fatal(event)
	}
	if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectLifecycleRejected) {
		t.Fatalf("missing selection event = %+v", event)
	}
}

func TestCAS14LifecycleBlocksNonBaselineSandboxAndEnabledCapabilities(t *testing.T) {
	tests := map[string]struct {
		native       NativePolicySelection
		capabilities CapabilitySelection
	}{
		"sandbox": {
			native: NativePolicySelection{ApprovalRef: humanReviewPolicyRef, SandboxRef: broaderNativeSandboxPolicyRef, SandboxSessionConfirmed: true},
		},
		"enabled_capability": {
			capabilities: CapabilitySelection{Enabled: []CapabilityChoice{{CapabilityRef: "stable-safe"}}},
		},
		"mapped_attestation_capability": {
			capabilities: CapabilitySelection{Enabled: []CapabilityChoice{{CapabilityRef: requestAttestationCapabilityRef, SessionConfirmed: true}}},
		},
	}
	for name, test := range tests {
		t.Run(name, func(t *testing.T) {
			s, _, _, _ := initializedUnselectedLifecycle(t)
			policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", test.native, test.capabilities)
			client := requireLifecycleClient(t, s)
			before := protocolRequestID(client)
			if _, err := s.StartThread(context.Background(), policy); !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("unsupported lifecycle dimension error = %v", err)
			}
			if after := protocolRequestID(client); after != before {
				t.Fatalf("unsupported lifecycle dimension was dispatched: request id %d -> %d", before, after)
			}
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectUnsupportedCapability) {
				t.Fatalf("unsupported lifecycle dimension event = %+v", event)
			}
		})
	}
}

func TestCAS14MappedAttestationCapabilityRejectsEveryLifecycleOperationBeforeRequest(t *testing.T) {
	operations := map[string]func(*Supervisor, LifecycleReference, LifecycleReference, LifecyclePolicy) error{
		"start_thread": func(s *Supervisor, _ LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartThread(context.Background(), policy)
			return err
		},
		"read_thread": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ReadThread(context.Background(), thread, policy)
			return err
		},
		"resume_thread": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ResumeThread(context.Background(), thread, policy)
			return err
		},
		"start_turn": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
			return err
		},
		"steer_turn": func(s *Supervisor, _ LifecycleReference, turn LifecycleReference, policy LifecyclePolicy) error {
			return s.SteerTurn(context.Background(), turn, policy, "turn-input-1")
		},
	}
	for name, operation := range operations {
		t.Run(name, func(t *testing.T) {
			s, _, _, _ := initializedUnselectedLifecycle(t)
			policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", NativePolicySelection{}, CapabilitySelection{Enabled: []CapabilityChoice{{CapabilityRef: requestAttestationCapabilityRef, SessionConfirmed: true}}})
			s.mu.Lock()
			s.lifecycle.threadID = s.session.SessionID
			s.lifecycle.turnID = "turn-1"
			s.lifecycle.active = true
			s.lifecycle.steerable = true
			s.mu.Unlock()
			thread := s.lifecycleReference("")
			turn := s.lifecycleReference("turn-1")
			client := requireLifecycleClient(t, s)
			before := protocolRequestID(client)
			if err := operation(s, thread, turn, policy); !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("mapped attestation capability lifecycle error = %v", err)
			}
			if after := protocolRequestID(client); after != before {
				t.Fatalf("mapped attestation capability dispatched %s: request id %d -> %d", name, before, after)
			}
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectUnsupportedCapability) {
				t.Fatalf("mapped attestation capability rejection = %+v", event)
			}
		})
	}
}

func TestCAS14MappedNonBaselineSandboxRejectsEveryLifecycleOperationBeforeRequest(t *testing.T) {
	operations := map[string]func(*Supervisor, LifecycleReference, LifecycleReference, LifecyclePolicy) error{
		"start_thread": func(s *Supervisor, _ LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartThread(context.Background(), policy)
			return err
		},
		"read_thread": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ReadThread(context.Background(), thread, policy)
			return err
		},
		"resume_thread": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ResumeThread(context.Background(), thread, policy)
			return err
		},
		"start_turn": func(s *Supervisor, thread LifecycleReference, _ LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
			return err
		},
		"steer_turn": func(s *Supervisor, _ LifecycleReference, turn LifecycleReference, policy LifecyclePolicy) error {
			return s.SteerTurn(context.Background(), turn, policy, "turn-input-1")
		},
	}
	for name, operation := range operations {
		t.Run(name, func(t *testing.T) {
			s, _, _, _ := initializedUnselectedLifecycle(t)
			policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", NativePolicySelection{
				ApprovalRef:             humanReviewPolicyRef,
				SandboxRef:              broaderNativeSandboxPolicyRef,
				SandboxSessionConfirmed: true,
			}, CapabilitySelection{})
			s.mu.Lock()
			s.lifecycle.threadID = s.session.SessionID
			s.lifecycle.turnID = "turn-1"
			s.lifecycle.active = true
			s.lifecycle.steerable = true
			s.mu.Unlock()
			thread := s.lifecycleReference("")
			turn := s.lifecycleReference("turn-1")
			client := requireLifecycleClient(t, s)
			before := protocolRequestID(client)
			if err := operation(s, thread, turn, policy); !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("mapped non-baseline sandbox lifecycle error = %v", err)
			}
			if after := protocolRequestID(client); after != before {
				t.Fatalf("mapped non-baseline sandbox dispatched %s: request id %d -> %d", name, before, after)
			}
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectUnsupportedCapability) {
				t.Fatalf("mapped non-baseline sandbox rejection = %+v", event)
			}
		})
	}
}

func TestCAS14LifecycleOperationsRejectCallerPolicyDriftBeforeRequest(t *testing.T) {
	operations := map[string]func(*Supervisor, LifecycleReference, LifecyclePolicy) error{
		"read": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ReadThread(context.Background(), thread, policy)
			return err
		},
		"resume": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ResumeThread(context.Background(), thread, policy)
			return err
		},
		"start_turn": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
			return err
		},
		"steer_turn": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			return s.SteerTurn(context.Background(), thread, policy, "turn-input-1")
		},
	}
	for name, operation := range operations {
		t.Run(name, func(t *testing.T) {
			s, child, scanner, policy := initializedSelectedLifecycle(t)
			thread := startThreadForTest(t, s, child, scanner, policy)
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			if name == "steer_turn" {
				thread = startDriftFixtureTurn(t, s, child, scanner, thread, policy)
				if event := nextEvent(t, s); event.State != providersession.StateRunning {
					t.Fatal(event)
				}
			}
			client := requireLifecycleClient(t, s)
			before := protocolRequestID(client)
			drifted := policy
			drifted.Model = PinnedModel
			if err := operation(s, thread, drifted); !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("caller policy drift error = %v", err)
			}
			if after := protocolRequestID(client); after != before {
				t.Fatalf("drifted lifecycle request was sent: request id %d -> %d", before, after)
			}
			if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectPolicyMismatch) {
				t.Fatalf("caller policy drift event = %+v", event)
			}
		})
	}
}

func TestCAS14LifecycleRejectsCatalogAndEffectiveSnapshotDriftBeforeRequest(t *testing.T) {
	tests := map[string]func(*Supervisor){
		"catalog_drift": func(s *Supervisor) {
			s.modelCatalog.Options[0].ReasoningRef = "drifted"
		},
		"selected_effective_mismatch": func(s *Supervisor) {
			s.effectivePolicy.EffectiveModelRef = PinnedModel
		},
	}
	for name, mutate := range tests {
		t.Run(name, func(t *testing.T) {
			s, child, scanner, policy := initializedSelectedLifecycle(t)
			thread := startThreadForTest(t, s, child, scanner, policy)
			client := requireLifecycleClient(t, s)
			before := protocolRequestID(client)
			s.mu.Lock()
			mutate(s)
			s.mu.Unlock()
			if _, err := s.ReadThread(context.Background(), thread, policy); !errors.Is(err, ErrLifecycleRejected) {
				t.Fatalf("stored policy drift error = %v", err)
			}
			if after := protocolRequestID(client); after != before {
				t.Fatalf("stored policy drift request was sent: request id %d -> %d", before, after)
			}
			if event := nextEvent(t, s); event.State != providersession.StateReady {
				t.Fatal(event)
			}
			if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Summary != string(DisconnectPolicyMismatch) {
				t.Fatalf("stored policy drift event = %+v", event)
			}
		})
	}
}

func TestCAS14NativeAutoReviewThreadRejectsEveryPolicyDriftBeforeRequest(t *testing.T) {
	operations := map[string]func(*Supervisor, LifecycleReference, LifecyclePolicy) error{
		"read": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ReadThread(context.Background(), thread, policy)
			return err
		},
		"resume": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.ResumeThread(context.Background(), thread, policy)
			return err
		},
		"start_turn": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
			return err
		},
		"steer_turn": func(s *Supervisor, thread LifecycleReference, policy LifecyclePolicy) error {
			return s.SteerTurn(context.Background(), thread, policy, "turn-input-1")
		},
	}
	drifts := map[string]struct {
		mutateStored func(*Supervisor)
		mutateCaller func(*LifecyclePolicy)
	}{
		"mapping_missing": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval[1].providerPolicy, s.nativePolicyCatalog.Approval[1].providerReviewer = "", ""
		}},
		"mapping_partial": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval[1].providerReviewer = ""
		}},
		"mapping_ambiguous": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval[1].providerReviewer = providerApprovalsReviewerUser
		}},
		"mapping_changed": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval[1].providerReviewer = "guardian_subagent"
		}},
		"selection_changed": {mutateStored: func(s *Supervisor) {
			s.effectivePolicy.Approval.SelectedRef = humanReviewPolicyRef
		}},
		"catalog_changed": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.CatalogRef = "policy-catalog-stale"
		}},
		"effective_changed": {mutateStored: func(s *Supervisor) {
			s.effectivePolicy.Approval.EffectiveRef = humanReviewPolicyRef
		}},
		"confirmation_missing": {mutateStored: func(s *Supervisor) {
			s.effectivePolicy.Approval.SessionConfirmed = false
		}},
		"option_removed": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval = s.nativePolicyCatalog.Approval[:1]
		}},
		"option_unavailable": {mutateStored: func(s *Supervisor) {
			s.nativePolicyCatalog.Approval[1].Available = false
		}},
		"caller_policy_changed": {mutateCaller: func(policy *LifecyclePolicy) {
			policy.Reviewer = providerApprovalsReviewerUser
			policy.AutoReview = false
		}},
	}

	for operationName, operation := range operations {
		for driftName, drift := range drifts {
			t.Run(operationName+"/"+driftName, func(t *testing.T) {
				s, child, scanner, policy := initializedAutoReviewLifecycle(t)
				thread := startThreadForTest(t, s, child, scanner, policy)
				if event := nextEvent(t, s); event.State != providersession.StateReady {
					t.Fatal(event)
				}
				if operationName == "steer_turn" {
					thread = startDriftFixtureTurn(t, s, child, scanner, thread, policy)
					if event := nextEvent(t, s); event.State != providersession.StateRunning {
						t.Fatal(event)
					}
				}
				client := requireLifecycleClient(t, s)
				before := protocolRequestID(client)
				if drift.mutateStored != nil {
					s.mu.Lock()
					drift.mutateStored(s)
					s.mu.Unlock()
				}
				if drift.mutateCaller != nil {
					drift.mutateCaller(&policy)
				}
				if err := operation(s, thread, policy); !errors.Is(err, ErrLifecycleRejected) {
					t.Fatalf("policy drift error = %v", err)
				}
				if after := protocolRequestID(client); after != before {
					t.Fatalf("drifted lifecycle request was sent: request id %d -> %d", before, after)
				}
				if event := nextEvent(t, s); event.State != providersession.StateDisconnected {
					t.Fatalf("policy drift event = %+v", event)
				}
			})
		}
	}
}

func TestTurnReplyRecordedBeforeAuditCompletes(t *testing.T) {
	s, child, scanner, policy := initializedSelectedLifecycle(t)
	thread := startThreadForTest(t, s, child, scanner, policy)
	store := &approvalAuditGate{entered: make(chan struct{}), release: make(chan struct{})}
	release := sync.OnceFunc(func() { close(store.release) })
	defer release()
	s.audit.mu.Lock()
	store.AuditStore = s.audit.store
	s.audit.store = store
	s.audit.mu.Unlock()
	result := make(chan error, 1)
	go func() {
		_, err := s.StartTurn(context.Background(), thread, policy, "turn-input-1")
		result <- err
	}()
	lifecycleRequest(t, scanner, "turn/start", 3)
	if !s.TurnStartPending() {
		t.Error("missing pending turn before native reply")
	}
	_, _ = child.stdoutW.Write([]byte(response(3, `{"turn":{"id":"turn-1","status":"inProgress"}}`)))
	select {
	case <-store.entered:
		if s.TurnStartPending() {
			t.Error("accepted turn still waiting for a reply during audit")
		}
	case <-time.After(time.Second):
		t.Error("turn did not reach the audit store")
	}
	release()
	if err := <-result; err != nil {
		t.Fatal(err)
	}
}

func TestTurnWrittenSinkRequiresFullWriteBeforeReply(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	cleanupLifecycleFixture(t, s, child)
	written := make(chan string, 2)
	if err := s.SetTurnWrittenSink(func(id string) { written <- id }); err != nil {
		t.Fatal(err)
	}
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	if s.SetTurnWrittenSink(func(string) {}) == nil {
		t.Fatal("allowed replacement after startup")
	}
	scanner := bufio.NewScanner(child.stdinR)
	policy := selectLifecyclePolicyForTest(t, s, "model-stable-b", "medium", NativePolicySelection{}, CapabilitySelection{})
	thread := startThreadForTest(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	_, err := s.StartPromptTurnWithClaim(ctx, thread, policy, "stop in claim", func() error {
		cancel()
		return nil
	})
	if !errors.Is(err, ErrClaimRejected) {
		t.Fatalf("cancelled claim: %v", err)
	}
	select {
	case id := <-written:
		t.Fatalf("unwritten prompt published thread %s", id)
	default:
	}

	result := make(chan error, 1)
	go func() {
		_, err := s.StartPromptTurnWithClaim(context.Background(), thread, policy, "retry", nil)
		result <- err
	}()
	_ = lifecycleRequest(t, scanner, "turn/start", 4)
	select {
	case id := <-written:
		if id != thread.Session.SessionID {
			t.Fatalf("published thread %s", id)
		}
	case <-time.After(time.Second):
		t.Fatal("write announcement waited for the start reply")
	}
	_, _ = child.stdoutW.Write([]byte(response(4, `{"thread":{"id":"thread-1"},"turn":{"id":"turn-1","status":"inProgress"}}`)))
	if err := <-result; err != nil {
		t.Fatal(err)
	}
}
