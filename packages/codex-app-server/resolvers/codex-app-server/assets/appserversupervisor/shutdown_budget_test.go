package appserversupervisor

import (
	"bufio"
	"context"
	"errors"
	"io"
	"sync"
	"testing"
	"time"
)

type budgetCloseObserver struct {
	io.WriteCloser
	once   sync.Once
	closed chan struct{}
}

func (c *budgetCloseObserver) Close() error {
	err := c.WriteCloser.Close()
	c.once.Do(func() { close(c.closed) })
	return err
}

type budgetShutdownChild struct {
	*fakeChild
	stdin       *budgetCloseObserver
	killOnce    sync.Once
	killStarted chan struct{}
}

func newBudgetShutdownChild() *budgetShutdownChild {
	child := newFakeChild()
	return &budgetShutdownChild{
		fakeChild:   child,
		stdin:       &budgetCloseObserver{WriteCloser: child.stdinW, closed: make(chan struct{})},
		killStarted: make(chan struct{}),
	}
}

func (c *budgetShutdownChild) Stdin() io.WriteCloser { return c.stdin }

func (c *budgetShutdownChild) Kill() error {
	c.mu.Lock()
	c.killCalls++
	c.mu.Unlock()
	c.killOnce.Do(func() { close(c.killStarted) })
	// Tests control Wait completion independently of successful signal delivery.
	return nil
}

func startBudgetSupervisor(t *testing.T, grace time.Duration) (*Supervisor, *budgetShutdownChild) {
	t.Helper()
	child := newBudgetShutdownChild()
	t.Cleanup(func() {
		child.exit(errors.New("fixture cleanup"))
		_ = child.stdoutW.Close()
	})
	deadlines := testDeadlines()
	deadlines.Shutdown = grace
	deadlines.Kill = 3 * time.Second
	deadlines.Liveness = 5 * time.Second
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, deadlines)
	started := make(chan error, 1)
	go func() { started <- s.Start(context.Background()) }()
	scanner := bufio.NewScanner(child.stdinR)
	_ = awaitRecoveryRPC(t, child.fakeChild, scanner, started, "initialize", 1)
	info := `{"userAgent":"codex/0.144.1","codexHome":"/tmp","platformFamily":"unix","platformOs":"linux"}`
	_, _ = child.stdoutW.Write([]byte(response(1, info)))
	// Start can return as soon as the pipe accepts initialized. Its success
	// must not race the scanner handing that last frame to this goroutine.
	_ = awaitRecoveryFrame[error](t, child.fakeChild, scanner, nil)
	if err := awaitRecoveryResult(t, child.fakeChild, started); err != nil {
		t.Fatal(err)
	}
	return s, child
}

func awaitBudgetSignal(t *testing.T, signal <-chan struct{}, ctx context.Context, description string) {
	t.Helper()
	select {
	case <-signal:
	case <-ctx.Done():
		t.Fatalf("%s: %v", description, ctx.Err())
	}
}

func TestShutdownReservesCallerBudgetForKillAndReap(t *testing.T) {
	s, child := startBudgetSupervisor(t, 3*time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), 900*time.Millisecond)
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- s.Shutdown(ctx) }()
	awaitBudgetSignal(t, child.killStarted, ctx, "kill was not sent within caller budget")
	select {
	case err := <-result:
		t.Fatalf("returned before child exit was confirmed: %v", err)
	default:
	}
	child.exit(errors.New("killed"))
	select {
	case err := <-result:
		if err != nil {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("caller budget left no time to confirm child exit")
	}
	record := s.ShutdownRecord()
	if !record.Forced || record.ExitedAt.IsZero() || record.KillRequestedAt.IsZero() || child.killed() != 1 {
		t.Fatalf("missing bounded escalation evidence: %+v, kills=%d", record, child.killed())
	}
}

func TestShutdownDeadlineShortensAlreadyRequestedGrace(t *testing.T) {
	s, child := startBudgetSupervisor(t, 3*time.Second)
	s.fail(DisconnectLivenessDeadline)
	ctx, cancel := context.WithTimeout(context.Background(), 900*time.Millisecond)
	defer cancel()
	awaitBudgetSignal(t, child.stdin.closed, ctx, "background shutdown did not close stdin")
	result := make(chan error, 1)
	go func() { result <- s.Shutdown(ctx) }()
	awaitBudgetSignal(t, child.killStarted, ctx, "existing shutdown ignored caller budget")
	child.exit(errors.New("killed"))
	select {
	case err := <-result:
		if err != nil {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("existing shutdown did not confirm the reaped child")
	}
}

func TestShutdownDeadlineShortensAlreadyRunningReapWait(t *testing.T) {
	s, child := startBudgetSupervisor(t, time.Millisecond)
	background := make(chan error, 1)
	go func() { background <- s.Shutdown(context.Background()) }()
	watchdog, stopWatchdog := context.WithTimeout(context.Background(), 2*time.Second)
	defer stopWatchdog()
	awaitBudgetSignal(t, child.killStarted, watchdog, "background shutdown did not reach kill")
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	if err := s.Shutdown(ctx); !errors.Is(err, ErrKillDeadline) {
		t.Fatalf("existing reap wait did not finish before caller expiry: %v", err)
	}
	select {
	case err := <-background:
		if !errors.Is(err, ErrKillDeadline) {
			t.Fatalf("background shutdown disagreed on outcome: %v", err)
		}
	case <-watchdog.Done():
		t.Fatal("background shutdown did not settle its tightened budget")
	}
	if child.killed() != 1 {
		t.Fatal("tightening shutdown sent a duplicate kill")
	}
}

func TestShutdownCallerCancellationEscalatesWithoutWaitingConfiguredGrace(t *testing.T) {
	s, child := startBudgetSupervisor(t, 3*time.Second)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := make(chan error, 1)
	go func() { result <- s.Shutdown(ctx) }()
	watchdog, stopWatchdog := context.WithTimeout(context.Background(), 2*time.Second)
	defer stopWatchdog()
	awaitBudgetSignal(t, child.stdin.closed, watchdog, "shutdown did not close stdin")
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("unexpected cancellation result: %v", err)
		}
	case <-watchdog.Done():
		t.Fatal("cancelled shutdown call did not return")
	}
	awaitBudgetSignal(t, child.killStarted, watchdog, "cancellation left child in configured grace")
}

func TestShutdownShortBudgetPreservesGracefulEOFExit(t *testing.T) {
	s, child := startBudgetSupervisor(t, 3*time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), 900*time.Millisecond)
	defer cancel()
	go func() {
		select {
		case <-child.stdin.closed:
			child.exit(nil)
		case <-ctx.Done():
		}
	}()
	if err := s.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	if child.killed() != 0 || s.ShutdownRecord().Forced || !s.ShutdownRecord().ExitSuccessful {
		t.Fatalf("graceful EOF exit was forced: %+v", s.ShutdownRecord())
	}
}
