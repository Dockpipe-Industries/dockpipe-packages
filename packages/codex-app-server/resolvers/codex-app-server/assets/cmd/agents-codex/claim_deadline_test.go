package main

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func TestVerifiedContinuationPublishesAfterCallerStopsWaiting(t *testing.T) {
	bridge, active, request := shutdownIdleContinuationFixture(t)
	waitCtx, stopWaiting := context.WithCancel(context.Background())
	defer stopWaiting()
	syncStarted := make(chan struct{})
	releaseSync := make(chan struct{})
	workerDone := make(chan struct{})
	t.Cleanup(func() {
		releaseGate(releaseSync)
		select {
		case <-workerDone:
		case <-time.After(3 * time.Second):
			t.Error("claim publication worker did not finish cleanup")
		}
	})
	bridge.reservation.syncDirectory = func(directory string) error {
		// Promotion is the first publication sync that uses this seam.
		// The staged record and both evidence sets still belong to the lock.
		select {
		case <-syncStarted:
		default:
			close(syncStarted)
			<-releaseSync
		}
		return appserversupervisor.SyncDirectory(directory)
	}

	finalization := make(chan error, 1)
	caller := make(chan bool, 1)
	go func() {
		_, finalized := active.claim.finish(waitCtx, func() error {
			defer close(workerDone)
			err := bridge.finalizeContinuation(active, terminal("success", ""), true, true, nil, func() error {
				err := bridge.supervisor.VerifyIdleContinuation(waitCtx)
				stopWaiting()
				return err
			})
			finalization <- err
			return err
		})
		caller <- finalized
	}()

	select {
	case finalized := <-caller:
		if finalized {
			t.Fatal("the caller waited for publication beyond its cancellation")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("the caller did not return after idle verification ended its wait")
	}
	select {
	case <-syncStarted:
	case err := <-finalization:
		t.Fatalf("publication stopped before reaching the durable handoff: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("publication did not proceed after the caller returned")
	}

	assertContinuationEvidence(t, bridge)
	if lock, err := acquireClaimLock(bridge.reservation.path + ".lock"); err == nil {
		_ = lock.Close()
		t.Fatal("another bridge acquired the claim during publication")
	}

	releaseGate(releaseSync)
	select {
	case err := <-finalization:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("publication did not settle after its sync completed")
	}
	resumed := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, resumed, "success", "thread", "delta", "usage", "done")
	if resumed[0].Thread != request.Thread || resumed[3].Text != "" {
		t.Fatalf("the completed successor did not support native idle recovery: %+v", resumed)
	}
}

func TestVerifiedContinuationKeepsEvidenceWhenStagingFails(t *testing.T) {
	bridge, active, request := shutdownIdleContinuationFixture(t)
	path := bridge.reservation.path
	invalidStage := path + ".successor"
	if err := os.WriteFile(invalidStage, []byte("malformed stage"), 0o600); err != nil {
		t.Fatal(err)
	}

	ctx, stop := context.WithTimeout(context.Background(), 3*time.Second)
	defer stop()
	err := bridge.finalizeContinuation(active, terminal("success", ""), true, true, nil, func() error {
		if err := bridge.supervisor.VerifyIdleContinuation(ctx); err != nil {
			t.Fatal(err)
		}
		return nil
	})
	if err == nil {
		t.Fatal("publication ignored a conflicting stage")
	}
	assertContinuationEvidence(t, bridge)
	lock, err := acquireClaimLock(path + ".lock")
	if err != nil {
		t.Fatalf("failed publication kept the claim lock: %v", err)
	}
	if err := lock.Close(); err != nil {
		t.Fatal(err)
	}

	// With no verified stage, the held predecessor alone cannot be resumed.
	if err := os.Remove(invalidStage); err != nil {
		t.Fatal(err)
	}
	reserved, err := reserveIdle(path, "another-attempt", request)
	if reserved != nil || !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the consumed claim became reusable after failed publication: %v", err)
	}
}

func shutdownIdleContinuationFixture(t *testing.T) (*adapter, setupResult, inputMessage) {
	t.Helper()
	workspace, state := fakeEnvironment(t)
	workspace, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	request := inputMessage{Version: 1, Operation: "start", Prompt: "terminal preview", StateDir: state, Reasoning: "low"}
	initial := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, initial, "success", "thread", "tool", "tool", "tool", "tool", "done")
	request.Thread = initial[0].Thread
	request.Prompt = "resume with no deltas"
	codex, err := codexExecutable()
	if err != nil {
		t.Fatal(err)
	}
	output := newOutputStream(io.Discard, nil)
	t.Cleanup(func() { output.close() })
	bridge, err := newAdapter(request, workspace, codex, output)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = bridge.reservation.lock.Close() })
	t.Cleanup(func() {
		ctx, stop := context.WithTimeout(context.Background(), 3*time.Second)
		defer stop()
		_ = bridge.supervisor.Shutdown(ctx)
	})

	ctx, stop := context.WithTimeout(context.Background(), 5*time.Second)
	defer stop()
	active := bridge.setup(ctx, turnPrompt{text: request.Prompt})
	if active.err != nil || !active.attempted {
		t.Fatalf("fixture did not dispatch its resumed turn: %+v", active)
	}
	for {
		select {
		case event := <-bridge.supervisor.Events():
			if event.Summary != "thread_idle" {
				continue
			}
			if err := bridge.supervisor.Shutdown(ctx); err != nil {
				t.Fatal(err)
			}
			if err := bridge.supervisor.WaitDisconnect(ctx); err != nil {
				t.Fatal(err)
			}
			return bridge, active, request
		case <-ctx.Done():
			t.Fatal("fixture did not confirm idle after the turn")
		}
	}
}

func assertContinuationEvidence(t *testing.T, bridge *adapter) {
	t.Helper()
	for _, claim := range []idleClaim{bridge.reservation.claim, bridge.claim} {
		attempt := evidenceDirectory(bridge.state, claim.Directory)
		for _, name := range []string{"snapshots", "audit"} {
			entries, err := os.ReadDir(filepath.Join(attempt, name))
			if err != nil || len(entries) == 0 {
				t.Fatalf("missing %s evidence for %s: %v", name, claim.Directory, err)
			}
		}
	}
	held, err := readIdle(bridge.reservation.held)
	if err != nil || held != bridge.reservation.claim {
		t.Fatalf("the consumed predecessor was lost or replaced: %v", err)
	}
}

func releaseGate(gate chan struct{}) {
	select {
	case <-gate:
	default:
		close(gate)
	}
}

func TestReviewBindingFollowsDurablePublication(t *testing.T) {
	for _, failure := range []struct {
		name       string
		syncNumber int
		published  bool
	}{
		{"promotion sync", 1, false},
		{"evidence removal sync", 2, true},
		{"predecessor removal sync", 3, true},
	} {
		t.Run(failure.name, func(t *testing.T) {
			bridge, active, request := shutdownIdleContinuationFixture(t)
			bridge.review = true
			syncs := 0
			bridge.reservation.syncDirectory = func(directory string) error {
				syncs++
				if syncs == failure.syncNumber {
					return errors.New("injected sync failure")
				}
				return appserversupervisor.SyncDirectory(directory)
			}
			event := bridge.finish(active, terminal("success", "Reviewed."), true)
			if syncs != failure.syncNumber || event.Status != "success" {
				t.Fatalf("expected failure at sync %d, got %d with %+v", failure.syncNumber, syncs, event)
			}
			if failure.published {
				if event.Thread != request.Thread || event.Text != "Reviewed. Codex continuation saved. Previous session cleanup is pending." {
					t.Fatalf("missing durable review acknowledgment: %+v", event)
				}
			} else if event.Thread != "" || event.Text != "Reviewed. Codex continuation could not be saved." {
				t.Fatalf("acknowledged an unsynced review: %+v", event)
			}
			resumed := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, resumed, "success", "thread", "delta", "usage", "done")
			if resumed[0].Thread != request.Thread {
				t.Fatalf("resumed another thread: %+v", resumed)
			}
		})
	}
}
