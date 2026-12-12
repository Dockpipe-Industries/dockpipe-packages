package main

import (
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestIdleClaimSurvivesOwnerExitOnlyBeforeDispatch(t *testing.T) {
	for _, consume := range []bool{false, true} {
		name := "before_dispatch"
		if consume {
			name = "after_dispatch_boundary"
		}
		t.Run(name, func(t *testing.T) {
			root := t.TempDir()
			path := filepath.Join(root, "thread.idle")
			marker := filepath.Join(root, "owner-ready")
			claim := idleClaim{Evidence: "prior-evidence", Model: "model", Reasoning: "medium"}
			if _, err := publishIdle(path, claim); err != nil {
				t.Fatal(err)
			}
			executable, err := os.Executable()
			if err != nil {
				t.Fatal(err)
			}
			owner := exec.Command(executable, "hold-claim-fixture", path, marker, name)
			stdin, err := owner.StdinPipe()
			if err != nil {
				t.Fatal(err)
			}
			defer stdin.Close()
			if err := owner.Start(); err != nil {
				t.Fatal(err)
			}
			defer func() {
				_ = owner.Process.Kill()
				_ = owner.Wait()
			}()
			waitClaimFixture(t, marker)
			if conflicting, err := reserveIdle(path, "second", inputMessage{}); err == nil {
				_ = conflicting.finish(true)
				t.Fatal("another bridge acquired a live owner's claim")
			}
			if err := owner.Process.Kill(); err != nil {
				t.Fatal(err)
			}
			_ = owner.Wait()

			resumed, err := reserveIdle(path, "later", inputMessage{})
			if consume {
				if resumed != nil || !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("possibly dispatched prompt became eligible again, reservation=%v err=%v", resumed, err)
				}
				return
			}
			if err != nil || resumed.claim != claim {
				t.Fatalf("preflight exit lost the old claim, reservation=%v err=%v", resumed, err)
			}
			if err := resumed.finish(true); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestConsumedClaimRestoresOriginalEvidenceWhenWriteWasSkipped(t *testing.T) {
	path := filepath.Join(t.TempDir(), "thread.idle")
	claim := idleClaim{Evidence: "original", Model: "model", Reasoning: "high"}
	if _, err := publishIdle(path, claim); err != nil {
		t.Fatal(err)
	}
	reservation, err := reserveIdle(path, "cancelled", inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	if err := reservation.consume(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("claim remains eligible after consumption: %v", err)
	}
	if err := reservation.finish(true); err != nil {
		t.Fatal(err)
	}
	restored, err := readIdle(path)
	if err != nil || restored != claim {
		t.Fatalf("no-write outcome did not restore the original evidence: %+v, %v", restored, err)
	}
}

func waitClaimFixture(t *testing.T, marker string) {
	t.Helper()
	deadline := time.NewTimer(3 * time.Second)
	defer deadline.Stop()
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	for {
		if _, err := os.Stat(marker); err == nil {
			return
		}
		select {
		case <-ticker.C:
		case <-deadline.C:
			t.Fatal("fixture owner did not acquire the claim lock")
		}
	}
}

func holdClaimFixture(path, marker, phase string) error {
	owner, err := reserveIdle(path, "owner", inputMessage{})
	if err != nil {
		return err
	}
	defer owner.finish(true)
	if phase == "after_dispatch_boundary" {
		if err := owner.consume(); err != nil {
			return err
		}
	}
	if err := os.WriteFile(marker, nil, 0o600); err != nil {
		return err
	}
	_, err = io.Copy(io.Discard, os.Stdin)
	return err
}
