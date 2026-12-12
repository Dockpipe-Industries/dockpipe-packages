package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStagedSuccessorRequiresExactConsumedClaim(t *testing.T) {
	for _, variant := range []string{"exact predecessor", "missing predecessor", "different predecessor", "conflicting claim", "wrong workspace key"} {
		t.Run(variant, func(t *testing.T) {
			path, previous, successor, owner := consumedClaimFixture(t)
			_, staged, err := stageSuccessor(path, successor, owner)
			if err != nil || !staged {
				t.Fatalf("could not stage successor: %v", err)
			}
			if err := owner.lock.Close(); err != nil {
				t.Fatal(err)
			}
			switch variant {
			case "missing predecessor":
				if err := os.Remove(owner.held); err != nil {
					t.Fatal(err)
				}
			case "different predecessor":
				previous.Directory = strings.Repeat("c", 48)
				if err := os.Remove(owner.held); err != nil {
					t.Fatal(err)
				}
				if _, err := publishIdle(owner.held, previous); err != nil {
					t.Fatal(err)
				}
			case "conflicting claim":
				if _, err := publishIdle(path, previous); err != nil {
					t.Fatal(err)
				}
			case "wrong workspace key":
				otherPath := filepath.Join(filepath.Dir(path), "other.idle")
				if err := os.Rename(path+".successor", otherPath+".successor"); err != nil {
					t.Fatal(err)
				}
				path = otherPath
			}

			reserved, err := reserveIdle(path, strings.Repeat("d", 48), inputMessage{})
			if variant != "exact predecessor" {
				if reserved != nil {
					t.Cleanup(func() { _ = reserved.finish(true) })
					t.Fatalf("accepted %s", variant)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			defer reserved.finish(true)
			if reserved.phase != claimPublished || reserved.claim.Directory != successor.Directory {
				t.Fatalf("recovered the wrong generation: %+v", reserved.claim)
			}
			for _, retired := range []string{path + ".successor", owner.held} {
				if _, err := os.Stat(retired); !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("publication left %s behind: %v", retired, err)
				}
			}
		})
	}
}

func TestPublishedSuccessorCannotReplayAfterConsumption(t *testing.T) {
	for _, syncFailure := range []string{"after promotion", "after predecessor removal"} {
		t.Run(syncFailure, func(t *testing.T) {
			path, _, successor, owner := consumedClaimFixture(t)
			failed := errors.New("simulated directory sync failure")
			syncs := 0
			owner.syncDirectory = func(string) error {
				syncs++
				if (syncFailure == "after promotion" && syncs == 1) ||
					(syncFailure == "after predecessor removal" && syncs == 2) {
					return failed
				}
				return nil
			}
			recoverable, err := publishSuccessor(path, successor, owner)
			if !recoverable || !errors.Is(err, failed) {
				t.Fatalf("did not retain claim after sync failure: %v, %v", recoverable, err)
			}
			if err := owner.lock.Close(); err != nil {
				t.Fatal(err)
			}
			reserved, err := reserveIdle(path, strings.Repeat("d", 48), inputMessage{})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(owner.held); !errors.Is(err, os.ErrNotExist) {
				_ = reserved.finish(true)
				t.Fatalf("old consumed claim was not retired before reuse: %v", err)
			}
			stale := reserved.claim
			if err := reserved.prepare(); err != nil {
				_ = reserved.finish(true)
				t.Fatal(err)
			}
			if err := reserved.consume(); err != nil {
				_ = reserved.finish(true)
				t.Fatal(err)
			}
			// Simulate the current owner exiting after entering an uncertain write.
			if err := reserved.lock.Close(); err != nil {
				t.Fatal(err)
			}
			if _, err := publishIdle(path+".successor", stale); err != nil {
				t.Fatal(err)
			}
			reopened, err := reserveIdle(path, strings.Repeat("e", 48), inputMessage{})
			if reopened != nil || !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("a previously consumed successor could replay: %v, %v", reopened, err)
			}
		})
	}
}

func TestFreshSuccessorRequiresAnUnconsumedAnchor(t *testing.T) {
	path := filepath.Join(t.TempDir(), "fresh.idle")
	claim := idleClaim{Evidence: "evidence", Directory: strings.Repeat("a", 48), Model: "model", Reasoning: "high"}
	lock, err := acquireClaimLock(path + ".lock")
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	successor, staged, err := stageSuccessor(path, claim, nil)
	if err != nil || !staged {
		t.Fatalf("could not stage verified fresh successor: %v", err)
	}
	if err := lock.Close(); err != nil {
		t.Fatal(err)
	}

	reserved, err := reserveIdle(path, strings.Repeat("b", 48), inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	defer reserved.lock.Close()
	if reserved.claim != successor {
		t.Fatalf("fresh successor changed during promotion: %+v", reserved.claim)
	}
	// Publishing a fresh successor onto an existing claim must fail without
	// taking away that claim or leaving its lock held.
	if err := reserved.finish(true); err != nil {
		t.Fatal(err)
	}
	if staged, err := publishSuccessor(path, claim, nil); staged || err == nil {
		t.Fatalf("conflicting fresh publication was accepted: %v, %v", staged, err)
	}
	reserved, err = reserveIdle(path, strings.Repeat("b", 48), inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	defer reserved.lock.Close()
	if err := reserved.prepare(); err != nil {
		t.Fatal(err)
	}
	if err := reserved.consume(); err != nil {
		t.Fatal(err)
	}
	if err := reserved.lock.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := publishIdle(path+".successor", successor); err != nil {
		t.Fatal(err)
	}
	reopened, err := reserveIdle(path, strings.Repeat("c", 48), inputMessage{})
	if reopened != nil || !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("fresh successor replayed after consumption: %v, %v", reopened, err)
	}
}

func TestBridgeRecoversStagedSuccessorAndRechecksNativeIdle(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	workspace, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		t.Fatal(err)
	}
	start := inputMessage{Version: 1, Operation: "start", Prompt: "resume with no deltas", StateDir: state, Reasoning: "low"}
	initial := start
	initial.Prompt = "terminal preview"
	noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
	first := scriptedTurn(t, initial, noControl)
	checkEvents(t, first, "success", "thread", "tool", "tool", "done")
	start.Thread = first[0].Thread
	path := claimPath(state, workspace, start.Thread)
	prior, err := readIdle(path)
	if err != nil {
		t.Fatal(err)
	}
	second := scriptedTurn(t, start, noControl)
	checkEvents(t, second, "success", "thread", "delta", "usage", "done")
	next, err := readIdle(path)
	if err != nil || next.Directory == prior.Directory {
		t.Fatalf("turn did not publish its successor: %+v, %v", next, err)
	}

	// Leave the same names as an interrupted verified publication before the
	// final rename. The next attempt's real audit and snapshot remain intact.
	if err := os.Rename(path, path+".successor"); err != nil {
		t.Fatal(err)
	}
	if _, err := publishIdle(path+"."+next.Directory, prior); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENTS_CODEX_FIXTURE_FAIL_RESUME", "on")
	unavailable := scriptedTurn(t, start, noControl)
	checkEvents(t, unavailable, "failure", "done")
	retained, err := readIdle(path)
	if err != nil || retained != next {
		t.Fatalf("native resume failure consumed the staged generation: %+v, %v", retained, err)
	}
	t.Setenv("AGENTS_CODEX_FIXTURE_FAIL_RESUME", "")
	resumed := scriptedTurn(t, start, noControl)
	checkEvents(t, resumed, "success", "thread", "delta", "usage", "done")
	if resumed[0].Thread != start.Thread || resumed[3].Text != "" {
		t.Fatalf("stage recovery did not resume the exact idle thread: %+v", resumed)
	}
}

func consumedClaimFixture(t *testing.T) (string, idleClaim, idleClaim, *idleReservation) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "thread.idle")
	prior := idleClaim{
		Evidence: "prior-evidence", Directory: strings.Repeat("a", 48), Model: "model", Reasoning: "high",
	}
	successor := prior
	successor.Directory = strings.Repeat("b", 48)
	if _, err := publishIdle(path, prior); err != nil {
		t.Fatal(err)
	}
	owner, err := reserveIdle(path, successor.Directory, inputMessage{})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = owner.lock.Close() })
	if err := owner.prepare(); err != nil {
		t.Fatal(err)
	}
	if err := owner.consume(); err != nil {
		t.Fatal(err)
	}
	return path, prior, successor, owner
}
