package appserversupervisor

import (
	"bufio"
	"context"
	"errors"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func TestShutdownWhileLaunchIsPendingReapsLateChild(t *testing.T) {
	child := newFakeChild()
	launching := make(chan struct{})
	release := make(chan struct{})
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) {
		close(launching)
		<-release
		return child, nil
	}}, testDeadlines())
	started := make(chan error, 1)
	go func() { started <- s.Start(context.Background()) }()
	<-launching
	if err := s.Shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-started:
		close(release)
		if !errors.Is(err, ErrStartupShutdown) {
			t.Fatalf("pending startup = %v", err)
		}
	case <-time.After(time.Second):
		close(release)
		t.Fatal("shutdown did not cancel startup")
	}
	select {
	case <-child.wait:
	case <-time.After(time.Second):
		t.Fatal("late child did not exit")
	}
	select {
	case <-child.reaped:
	case <-time.After(time.Second):
		t.Fatal("late child was not reaped")
	}
}

func TestDisconnectWhenConsumerIsStalled(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	for len(s.events) < cap(s.events) {
		s.events <- providersession.Event{}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := s.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	if child.killed() != 1 {
		t.Fatal("cleanup depended on draining events")
	}
}

func TestDisconnectAuditFailureNotifiesConsumer(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, &failingAuditStore{err: errors.New("disk unavailable")})
	s.disconnect(DisconnectShutdown)
	if event := nextEvent(t, s); event.Summary != string(DisconnectAuditFailure) {
		t.Fatalf("unexpected failure report: %v", event)
	}
}

func TestConfirmedTextSurvivesExitUntilConsumed(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return newFakeChild(), nil }}, testDeadlines())
	s.completedTurnText = "answer"
	s.completedTurnTextRef = s.eventCorrelation("fixture-turn", "")
	s.disconnect(DisconnectChildExit)
	if text, ok := s.CompletedTurnText(); !ok || text != "answer" {
		t.Fatal("confirmed final answer lost")
	}
	if _, ok := s.CompletedTurnText(); ok {
		t.Fatal("confirmed answer retained after consumption")
	}
}

func TestPublicationWaitsForEarlierReservedEvent(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return newFakeChild(), nil }}, testDeadlines())
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: 1, OccurredAt: nowUTC(),
		Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateReady, Summary: "initialized",
	}
	s.sequence = 2
	later := event
	later.Sequence = 2
	done := make(chan bool, 1)
	go func() { done <- s.publish(later, "initialization", "completed", "ready") }()
	if !s.publish(event, "initialization", "completed", "ready") || !<-done {
		t.Fatal("ordered events failed")
	}
	if nextEvent(t, s).Sequence != 1 || nextEvent(t, s).Sequence != 2 {
		t.Fatal("events delivered out of order")
	}
}

func TestAuditFailureClosesReservedDelivery(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	s.sequence = 2
	reserved := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: 2, OccurredAt: nowUTC(),
		Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateReady, Summary: "initialized",
	}
	result := make(chan bool, 1)
	go func() {
		result <- s.publish(reserved, "initialization", "completed", "ready")
	}()
	s.auditFailure()
	if <-result {
		t.Fatal("reserved event published after terminal failure")
	}
	event := nextEvent(t, s)
	if event.Sequence != 1 || event.Summary != string(DisconnectAuditFailure) || len(s.events) != 0 {
		t.Fatalf("unexpected failure sequence: %+v", event)
	}
}

func TestShutdownDeadlineIncludesStateLock(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	s.started = true
	s.mu.Lock()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- s.Shutdown(ctx) }()
	select {
	case err := <-result:
		s.mu.Unlock()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("shutdown returned %v", err)
		}
	case <-time.After(time.Second):
		s.mu.Unlock()
		t.Fatal("shutdown deadline ignored")
	}
	select {
	case <-s.shutdownDone:
	case <-time.After(time.Second):
		t.Fatal("cleanup abandoned")
	}
}

func TestWaitRecordsExitStatusBeforeSignalling(t *testing.T) {
	for _, failure := range []error{nil, errors.New("private provider detail")} {
		child := newFakeChild()
		s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
		done := make(chan struct{})
		go s.waitForChild(child, done, nil)
		child.exit(failure)
		<-done
		record := s.ShutdownRecord()
		if record.ExitSuccessful != (failure == nil) || record.ExitedAt.IsZero() {
			t.Fatalf("child exit not recorded: %+v", record)
		}
	}
}

type stalledJournalStore struct {
	memoryAuditStore
	entered chan struct{}
	release chan struct{}
}

func (store *stalledJournalStore) Save(ctx context.Context, evidence string, data []byte) error {
	select {
	case store.entered <- struct{}{}:
	default:
	}
	<-store.release
	return store.memoryAuditStore.Save(ctx, evidence, data)
}

func TestOperationDeadlineDoesNotWaitForJournalSync(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	store := &stalledJournalStore{release: make(chan struct{})}
	defer close(store.release)
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, store)
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	done := make(chan bool, 1)
	go func() {
		done <- s.auditOperationContext(ctx, "lifecycle", "accepted", "running", "turn_started", providersession.Correlation{}, time.Now())
	}()
	select {
	case ok := <-done:
		if ok || s.State() != providersession.StateDisconnected {
			t.Fatal("unconfirmed audit permitted a lifecycle operation")
		}
	case <-time.After(time.Second):
		t.Fatal("stalled audit held the caller")
	}
}

func TestStartupTimeoutDoesNotWaitForDisconnectAudit(t *testing.T) {
	deadlines := testDeadlines()
	deadlines.Startup = 20 * time.Millisecond
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(ctx context.Context) (Child, error) {
		<-ctx.Done()
		return child, nil
	}}, deadlines)
	store := &stalledJournalStore{release: make(chan struct{})}
	defer close(store.release)
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, store)
	done := make(chan error, 1)
	go func() { done <- s.Start(context.Background()) }()
	select {
	case err := <-done:
		if !errors.Is(err, ErrStartupDeadline) || s.State() != providersession.StateDisconnected {
			t.Fatalf("startup failed to close promptly: %v", err)
		}
	case <-time.After(500 * time.Millisecond):
		t.Fatal("startup waited on disconnect audit")
	}
	select {
	case <-child.reaped:
	case <-time.After(time.Second):
		t.Fatal("late child not reaped")
	}
}

func TestIdleSaveFailureReplacesProvisionalEvent(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	s.sequence = 1
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: 1, OccurredAt: nowUTC(),
		Session: s.session, Kind: providersession.EventProgress, Summary: "thread_idle",
	}
	reason := s.publishOrdered(event, "event", "completed", "idle", func() DisconnectReason { return DisconnectPersistenceFailure })
	terminal := nextEvent(t, s)
	if reason != DisconnectPersistenceFailure || terminal.Sequence != 1 || terminal.Summary != string(DisconnectPersistenceFailure) || terminal.State != providersession.StateDisconnected {
		t.Fatalf("expected terminal failure at idle cursor: %+v", terminal)
	}
}

func TestCancelledPublicationDoesNotReuseAuditedTurnSequence(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: 1, OccurredAt: nowUTC(),
		Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateRunning, Summary: "turn_started",
	}
	reason := s.publishOrderedContext(ctx, event, "lifecycle", "accepted", "running", func() DisconnectReason {
		cancel()
		return ""
	})
	terminal := nextEvent(t, s)
	if reason != DisconnectAuditFailure || providersession.ValidateNextSequence(0, terminal.Sequence) != nil || terminal.Summary != string(DisconnectAuditFailure) {
		t.Fatalf("invalid stream termination: %+v", terminal)
	}
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		s.audit.mu.Lock()
		records := s.audit.document.Segments[0].Records
		complete := len(records) == 3 && records[0].EventSequence == 1 && records[1].Summary == "turn_started" && records[1].Outcome == "failed" && records[2].EventSequence == 2
		s.audit.mu.Unlock()
		if complete {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("delivery failure evidence missing")
}

func TestStartupBoundsHandshakeAndReadyPersistence(t *testing.T) {
	for _, stage := range []string{"handshake", "ready"} {
		t.Run(stage, func(t *testing.T) {
			deadlines := testDeadlines()
			deadlines.Startup = 100 * time.Millisecond
			child := newFakeChild()
			s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) {
				return child, nil
			}}, deadlines)
			store := &stalledJournalStore{entered: make(chan struct{}, 1), release: make(chan struct{})}
			defer close(store.release)
			s.audit = newAuditJournal(s.session, s.recoveryEvidence, store)
			started := time.Now()
			if stage == "ready" {
				go func() {
					scanner := bufio.NewScanner(child.stdinR)
					if scanner.Scan() {
						info := `{"userAgent":"codex/0.144.1","codexHome":"/tmp","platformFamily":"unix","platformOs":"linux"}`
						_, _ = child.stdoutW.Write([]byte(response(1, info)))
						scanner.Scan()
					}
				}()
			}
			done := make(chan error, 1)
			go func() { done <- s.Start(context.Background()) }()
			var result error
			select {
			case result = <-done:
			case <-time.After(500 * time.Millisecond):
				t.Fatal("handshake exceeded startup budget")
			}
			if !errors.Is(result, ErrStartupDeadline) || time.Since(started) > 500*time.Millisecond || s.Initialization().SchemaVersion != "" {
				t.Fatalf("startup status = %v, initialization = %+v", result, s.Initialization())
			}
			if stage == "ready" {
				select {
				case <-store.entered:
				default:
					t.Fatal("initialization never reached the ready audit")
				}
			}
			select {
			case <-child.reaped:
			case <-time.After(time.Second):
				t.Fatal("startup timeout abandoned child")
			}
		})
	}
}

func TestShutdownReturnsConfirmedExitWhileDisconnectAuditStalls(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) {
		return exitOnCloseChild{child}, nil
	}}, testDeadlines())
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	store := &stalledJournalStore{release: make(chan struct{})}
	defer close(store.release)
	s.audit.store = store
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	if err := s.Shutdown(ctx); err != nil || !s.ShutdownRecord().ExitSuccessful {
		t.Fatalf("shutdown result = %v, record = %+v", err, s.ShutdownRecord())
	}
	select {
	case <-s.disconnectPublished:
		t.Fatal("stalled audit was incorrectly confirmed")
	default:
	}
}

type rejectFirstSave struct {
	memoryAuditStore
	rejected bool
}

func (store *rejectFirstSave) Save(ctx context.Context, evidence string, data []byte) error {
	if !store.rejected {
		store.rejected = true
		return errors.New("save failed before installation")
	}
	return store.memoryAuditStore.Save(ctx, evidence, data)
}

func TestRejectedPublicationUsesNextAvailableJournalCursor(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, &rejectFirstSave{})
	if s.emit(providersession.StateReady, "initialized", "initialization", "completed") {
		t.Fatal("reported readiness after rejected save")
	}
	event := nextEvent(t, s)
	if providersession.ValidateNextSequence(0, event.Sequence) != nil || event.State != providersession.StateDisconnected {
		t.Fatalf("invalid stream termination: %+v", event)
	}
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		s.audit.mu.Lock()
		last := s.audit.document.LastEvent
		s.audit.mu.Unlock()
		if last == 1 {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("missing disconnect after pre-install rejection")
}

func TestShutdownWhileReadyAuditIsBlockedNeverDeliversReady(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) {
		return child, nil
	}}, testDeadlines())
	store := &stalledJournalStore{entered: make(chan struct{}, 1), release: make(chan struct{})}
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, store)
	go func() {
		scanner := bufio.NewScanner(child.stdinR)
		if scanner.Scan() {
			info := `{"userAgent":"codex/0.144.1","codexHome":"/tmp","platformFamily":"unix","platformOs":"linux"}`
			_, _ = child.stdoutW.Write([]byte(response(1, info)))
			scanner.Scan()
		}
	}()
	done := make(chan error, 1)
	go func() { done <- s.Start(context.Background()) }()
	select {
	case <-store.entered:
	case <-time.After(time.Second):
		close(store.release)
		t.Fatal("ready audit never started")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	err := s.Shutdown(ctx)
	close(store.release)
	if err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("reported readiness after shutdown")
		}
	case <-ctx.Done():
		t.Fatal("start did not terminate")
	}
	if event := nextEvent(t, s); event.State != providersession.StateDisconnected || event.Sequence != 1 {
		t.Fatalf("invalid readiness event: %+v", event)
	}
}

func TestDisconnectClosesOperationAuditAdmissionAndDrainsExistingWrites(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{}, testDeadlines())
	store := &stalledJournalStore{entered: make(chan struct{}, 1), release: make(chan struct{})}
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, store)
	appendOperation := func() bool {
		return s.auditOperation("lifecycle", "delivered", "running", "turn_steered", providersession.Correlation{}, time.Now())
	}
	done := make(chan bool, 1)
	go func() { done <- appendOperation() }()
	select {
	case <-store.entered:
	case <-time.After(time.Second):
		close(store.release)
		t.Fatal("operation did not reach storage")
	}
	s.disconnect(DisconnectShutdown)
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	err := s.WaitDisconnect(ctx)
	close(store.release)
	if !errors.Is(err, context.DeadlineExceeded) || !<-done {
		t.Fatalf("disconnect did not drain the admitted operation: %v", err)
	}
	wait, stop := context.WithTimeout(context.Background(), time.Second)
	defer stop()
	if err := s.WaitDisconnect(wait); err != nil {
		t.Fatal(err)
	}
	if appendOperation() {
		t.Fatal("late operation wrote after disconnect")
	}
}

func TestLateNilLaunchConfirmsNoChild(t *testing.T) {
	release := make(chan struct{})
	deadlines := testDeadlines()
	deadlines.Startup = 30 * time.Millisecond
	s := newTestSupervisor(t, fakeLauncher{start: func(ctx context.Context) (Child, error) {
		<-release
		return nil, ctx.Err()
	}}, deadlines)
	err := s.Start(context.Background())
	pending := s.ShutdownRecord()
	close(release)
	if !errors.Is(err, ErrStartupDeadline) || pending.NoChild {
		t.Fatalf("unconfirmed launch: %v %+v", err, pending)
	}
	deadline := time.After(time.Second)
	for !s.ShutdownRecord().NoChild {
		select {
		case <-deadline:
			t.Fatal("nil result was never recorded")
		case <-time.After(time.Millisecond):
		}
	}
}
