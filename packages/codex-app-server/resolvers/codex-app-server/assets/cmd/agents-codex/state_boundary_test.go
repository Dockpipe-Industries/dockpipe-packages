package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func TestStateDirectoryRejectsSymlinkedParentBeforeCreatingChild(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	workspace := filepath.Join(root, "workspace")
	if err := os.Mkdir(workspace, 0o700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(workspace, alias); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("directory symlinks unavailable: %v", err)
		}
		t.Fatal(err)
	}
	if _, err := sessionDirectory(filepath.Join(alias, "missing", "state"), workspace); err == nil {
		t.Fatal("state path through workspace symlink was accepted")
	}
	if _, err := os.Stat(filepath.Join(workspace, "missing")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("rejected state request touched workspace: %v", err)
	}
	outside := filepath.Join(root, "outside", "state")
	if actual, err := sessionDirectory(outside, workspace); err != nil || actual != outside {
		t.Fatalf("valid external state directory = %q, %v", actual, err)
	}
}

func TestClaimFinalizationRefusesLateHookAndWaitsForRunningHook(t *testing.T) {
	var restored bool
	unused := &dispatchClaim{}
	_, finished := unused.finish(context.Background(), func() error { restored = true; return nil })
	_, started := unused.start(true)
	if !finished || !restored || started {
		t.Fatal("a timed-out, not-yet-started claim hook could still run")
	}

	running := &dispatchClaim{}
	complete, started := running.start(true)
	if !started {
		t.Fatal("claim hook did not start")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	cleanup := make(chan struct{})
	if _, finished := running.finish(ctx, func() error { close(cleanup); return nil }); finished {
		t.Fatal("reservation finalized while its writer could still mutate it")
	}
	select {
	case <-cleanup:
		t.Fatal("cleanup raced the active hook")
	default:
	}
	committed, pending := running.seal()
	if !committed || pending == nil {
		t.Fatal("an irreversible operation in progress was not reported")
	}
	complete()
	select {
	case <-cleanup:
	case <-time.After(time.Second):
		t.Fatal("late hook completion did not release its reservation")
	}
}

func TestClaimFinalizationBoundsBlockedCleanupAndKeepsTheLock(t *testing.T) {
	path := filepath.Join(t.TempDir(), "thread.idle")
	initial := idleClaim{Evidence: "prior", Model: "model", Reasoning: "medium"}
	if _, err := publishIdle(path, initial); err != nil {
		t.Fatal(err)
	}
	reservation, err := reserveIdle(path, "current", inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	if err := reservation.prepare(); err != nil {
		t.Fatal(err)
	}
	if err := reservation.consume(); err != nil {
		t.Fatal(err)
	}

	syncEntered := make(chan struct{})
	releaseSync := make(chan struct{})
	synced := make(chan error, 1)
	reservation.syncDirectory = func(string) error {
		close(syncEntered)
		<-releaseSync
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	go func() {
		<-syncEntered
		cancel()
	}()
	var tracker *dispatchClaim
	_, finished := tracker.finish(ctx, func() error {
		err := reservation.finish(true)
		synced <- err
		return err
	})
	if finished {
		t.Fatal("cleanup returned before its blocked directory sync settled")
	}
	if concurrent, err := reserveIdle(path, "concurrent", inputMessage{}); err == nil {
		_ = concurrent.finish(true)
		t.Error("cleanup released the lock before its directory sync")
	}
	close(releaseSync)
	select {
	case err := <-synced:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("cleanup did not release the reservation")
	}
	restored, err := reserveIdle(path, "next", inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	defer restored.finish(true)
	if restored.claim != initial {
		t.Fatalf("rollback restored different evidence: %+v", restored.claim)
	}
}
