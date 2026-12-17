package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const (
	fixtureResumeActive       = "AGENTS_CODEX_FIXTURE_ACTIVE_RESUME"
	fixtureResumePromptMarker = "AGENTS_CODEX_FIXTURE_RESUMED_TURN_START"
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
	failures := []struct {
		name string
		at   int
	}{
		{name: "after promotion", at: 1},
		{name: "after evidence removal", at: 2},
		{name: "after predecessor removal", at: 3},
	}
	for _, failure := range failures {
		t.Run(failure.name, func(t *testing.T) {
			path, prior, successor, owner := consumedClaimFixture(t)
			root := filepath.Dir(path)
			priorAttempt := evidenceDirectory(root, prior.Directory)
			newAttempt := evidenceDirectory(root, successor.Directory)
			writeAttemptEvidence(t, priorAttempt)
			writeAttemptEvidence(t, newAttempt)

			failed := errors.New("simulated directory sync failure")
			syncs := 0
			owner.syncDirectory = func(directory string) error {
				syncs++
				if syncs == failure.at {
					return failed
				}
				return appserversupervisor.SyncDirectory(directory)
			}
			recoverable, err := publishSuccessor(path, successor, owner)
			if !recoverable || !errors.Is(err, failed) {
				t.Fatalf("did not retain claim after sync failure: %v, %v", recoverable, err)
			}
			if err := owner.lock.Close(); err != nil {
				t.Fatal(err)
			}

			switch failure.name {
			case "after promotion":
				if _, err := os.Stat(priorAttempt); err != nil {
					t.Fatalf("predecessor evidence was removed before promotion synced: %v", err)
				}
			case "after evidence removal":
				if _, err := os.Stat(owner.held); err != nil {
					t.Fatalf("lost the cleanup reference before evidence removal synced: %v", err)
				}
				// An uncommitted removal can be reversed by a crash. Leave
				// the old files visible so the next owner must clean them.
				writeAttemptEvidence(t, priorAttempt)
			case "after predecessor removal":
				if _, err := os.Stat(priorAttempt); !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("removed the cleanup reference before retiring prior evidence: %v", err)
				}
			}

			reserved, err := reserveIdle(path, strings.Repeat("d", 48), inputMessage{})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(owner.held); !errors.Is(err, os.ErrNotExist) {
				_ = reserved.finish(true)
				t.Fatalf("old consumed claim was not retired before reuse: %v", err)
			}
			if _, err := os.Stat(priorAttempt); !errors.Is(err, os.ErrNotExist) {
				_ = reserved.finish(true)
				t.Fatalf("recovery left the predecessor evidence behind: %v", err)
			}
			if _, err := os.Stat(filepath.Join(newAttempt, "audit.json")); err != nil {
				_ = reserved.finish(true)
				t.Fatalf("cleanup removed the successor evidence: %v", err)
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
	checkEvents(t, first, "success", "thread", "tool", "tool", "tool", "tool", "done")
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
	marker := filepath.Join(t.TempDir(), "resumed-prompt-sent")
	t.Setenv(fixtureResumePromptMarker, marker)
	t.Setenv(fixtureResumeActive, "on")
	unavailable := scriptedTurn(t, start, noControl)
	checkEvents(t, unavailable, "failure", "done")
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("an active native thread received a new prompt: %v", err)
	}
	retained, err := readIdle(path)
	if err != nil || retained != next {
		t.Fatalf("the active native reply consumed the staged generation: %+v, %v", retained, err)
	}

	t.Setenv(fixtureResumeActive, "")
	resumed := scriptedTurn(t, start, noControl)
	checkEvents(t, resumed, "success", "thread", "delta", "usage", "done")
	if resumed[0].Thread != start.Thread || resumed[3].Text != "" {
		t.Fatalf("stage recovery did not resume the exact idle thread: %+v", resumed)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("idle native thread did not receive the prompt: %v", err)
	}
}

func writeAttemptEvidence(t *testing.T, directory string) {
	t.Helper()
	if err := os.MkdirAll(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(directory, "audit.json"), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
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
