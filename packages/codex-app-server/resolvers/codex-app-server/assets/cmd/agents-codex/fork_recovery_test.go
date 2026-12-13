package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func recoverForkFrame(t *testing.T, state, attempt, parent string, readOnly bool) []outputMessage {
	t.Helper()
	frame := struct {
		Version   int    `json:"v"`
		Operation string `json:"op"`
		State     string `json:"state_dir"`
		Attempt   string `json:"fork_attempt"`
		Parent    string `json:"fork_thread"`
		ReadOnly  bool   `json:"read_only"`
	}{1, "recover_fork", state, attempt, parent, readOnly}
	return scriptedTurnWithInput(t, func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(frame)
	}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
}

func successfulRecoverableFork(t *testing.T) (string, string, string, idleClaim) {
	t.Helper()
	workspace, state := forkEnvironment(t)
	request := inputMessage{Version: 1, Operation: "start", Prompt: "fork parent", StateDir: state}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if messages[len(messages)-1].Status != "success" {
		t.Fatalf("seed failed: %+v", messages)
	}
	t.Setenv(fixtureForkMode, "success")
	attempt := strings.Repeat("a", 64)
	request.ForkThread = json.RawMessage(`"thread-fixture"`)
	request.ForkAttempt = json.RawMessage(`"` + attempt + `"`)
	request.Prompt = "fork child"
	messages = scriptedFork(t, request)
	last := messages[len(messages)-1]
	if last.Status != "success" || last.Thread != "thread-child" {
		t.Fatalf("fork failed: %+v", messages)
	}
	claim, err := readIdle(claimPath(state, workspace, "thread-child"))
	if err != nil {
		t.Fatal(err)
	}
	return workspace, state, attempt, claim
}

func TestRecoverForkAcknowledgesOnlyTheExactPublishedChildWithoutProvider(t *testing.T) {
	workspace, state, attempt, claim := successfulRecoverableFork(t)
	before, err := os.ReadFile(claimPath(state, workspace, "thread-child"))
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", t.TempDir())
	t.Setenv("DOCKPIPE_AGENTS_CODEX_BIN", "not-an-absolute-executable")
	for range 2 {
		messages := recoverForkFrame(t, state, attempt, "thread-fixture", false)
		if len(messages) != 1 || messages[0].Type != "done" || messages[0].Status != "success" || messages[0].ID != attempt || messages[0].Thread != "thread-child" {
			t.Fatalf("wrong local recovery receipt: %+v", messages)
		}
	}
	after, err := os.ReadFile(claimPath(state, workspace, "thread-child"))
	if err != nil || string(before) != string(after) {
		t.Fatalf("recovery changed child claim: %v", err)
	}
	if claim.Directory != forkAttemptDirectory(workspace, attempt) {
		t.Fatal("attempt directory was not bound to workspace/token")
	}
	proof, err := readForkProof(state, claim.Directory)
	if err != nil || proof.Child != "thread-child" || proof.Evidence != claim.Evidence {
		t.Fatalf("wrong prepared proof: %+v %v", proof, err)
	}
}

func TestRecoverForkRejectsMismatchesMissingProofAndAdvancedClaims(t *testing.T) {
	for _, variant := range []string{"attempt", "parent", "mode", "workspace", "source-state", "missing-proof", "missing-marker", "staged", "prepared", "missing-child", "advanced", "snapshot", "audit", "corrupt-proof", "missing-proof-key", "aliased-proof-key", "duplicate-proof-key", "oversized-proof", "proof-digest", "child-lock"} {
		t.Run(variant, func(t *testing.T) {
			workspace, state, attempt, claim := successfulRecoverableFork(t)
			parent, readOnly := "thread-fixture", false
			path := claimPath(state, workspace, "thread-child")
			proofPath := filepath.Join(evidenceDirectory(state, claim.Directory), forkProofName)
			switch variant {
			case "attempt":
				attempt = strings.Repeat("b", 64)
			case "parent":
				parent = "other-parent"
			case "mode":
				readOnly = true
			case "workspace":
				other, err := filepath.EvalSymlinks(t.TempDir())
				if err != nil {
					t.Fatal(err)
				}
				if err := os.Chdir(other); err != nil {
					t.Fatal(err)
				}
			case "source-state":
				state = t.TempDir()
			case "missing-proof":
				if err := os.Remove(proofPath); err != nil {
					t.Fatal(err)
				}
			case "missing-marker":
				if err := os.Remove(forkUsedPath(state, claim.Directory)); err != nil {
					t.Fatal(err)
				}
			case "staged", "prepared":
				suffix := ".successor"
				if variant == "prepared" {
					suffix = ".prepared"
				}
				if err := os.Rename(path, path+suffix); err != nil {
					t.Fatal(err)
				}
			case "missing-child":
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			case "advanced":
				claim.Directory = strings.Repeat("b", 48)
				claim.Evidence = "evidence-" + strings.Repeat("c", 48)
				if _, err := publishIdle(path, claim); err != nil {
					t.Fatal(err)
				}
			case "snapshot", "audit":
				folder := "snapshots"
				if variant == "audit" {
					folder = "audit"
				}
				root := filepath.Join(evidenceDirectory(state, claim.Directory), folder)
				entries, err := os.ReadDir(root)
				if err != nil || len(entries) != 1 {
					t.Fatal(err)
				}
				// The fixture deliberately corrupts a persisted proof document.
				if err := os.WriteFile(filepath.Join(root, entries[0].Name()), []byte(`{}`), 0o600); err != nil {
					t.Fatal(err)
				}
			case "corrupt-proof":
				if err := os.WriteFile(proofPath, []byte(`{}`), 0o600); err != nil {
					t.Fatal(err)
				}
			case "missing-proof-key", "aliased-proof-key", "duplicate-proof-key", "oversized-proof":
				data, err := os.ReadFile(proofPath)
				if err != nil {
					t.Fatal(err)
				}
				switch variant {
				case "missing-proof-key", "aliased-proof-key":
					var document map[string]json.RawMessage
					if err := json.Unmarshal(data, &document); err != nil {
						t.Fatal(err)
					}
					delete(document, "read_only")
					if variant == "aliased-proof-key" {
						document["Child"] = document["child"]
					}
					data, err = json.Marshal(document)
					if err != nil {
						t.Fatal(err)
					}
				case "duplicate-proof-key":
					// Raw framing deliberately adds a duplicate persisted key.
					data = append(data[:len(data)-1], []byte(`,"v":1}`)...)
				case "oversized-proof":
					data = []byte(strings.Repeat(" ", maxForkProofBytes+1))
				}
				if err := os.WriteFile(proofPath, data, 0o600); err != nil {
					t.Fatal(err)
				}
			case "proof-digest":
				proof, err := readForkProof(state, claim.Directory)
				if err != nil {
					t.Fatal(err)
				}
				proof.ClaimDigest = strings.Repeat("0", 64)
				data, err := json.Marshal(proof)
				if err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(proofPath, data, 0o600); err != nil {
					t.Fatal(err)
				}
			case "child-lock":
				lock, err := acquireClaimLock(path + ".lock")
				if err != nil {
					t.Fatal(err)
				}
				defer lock.Close()
			}
			messages := recoverForkFrame(t, state, attempt, parent, readOnly)
			if len(messages) != 1 || messages[0].Status != "failure" || messages[0].ID != "" || messages[0].Thread != "" {
				t.Fatalf("accepted %s: %+v", variant, messages)
			}
		})
	}
}

func TestForkRecoveryFrameRequiresExactKeysAndOpaqueAttempt(t *testing.T) {
	base := map[string]any{"v": 1, "op": "recover_fork", "state_dir": "/private/state", "fork_attempt": strings.Repeat("a", 64), "fork_thread": "parent", "read_only": false}
	for key := range base {
		request := make(map[string]any)
		for field, value := range base {
			if field != key {
				request[field] = value
			}
		}
		data, err := json.Marshal(request)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := decodeForkRecovery(data); err == nil {
			t.Fatalf("accepted absent %s", key)
		}
	}
	for key, value := range map[string]any{"prompt": "Do not replay", "model": "model", "thread": "child", "fork_attempt": strings.Repeat("A", 64), "read_only": nil} {
		request := make(map[string]any)
		for field, item := range base {
			request[field] = item
		}
		request[key] = value
		data, err := json.Marshal(request)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := decodeForkRecovery(data); err == nil {
			t.Fatalf("accepted invalid %s", key)
		}
	}
	// Duplicate and case-folded keys require raw framing to exercise ambiguity.
	for _, raw := range []string{
		`{"v":1,"op":"recover_fork","state_dir":"/state","fork_attempt":"` + strings.Repeat("a", 64) + `","fork_thread":"parent","read_only":false,"read_only":true}`,
		`{"v":1,"op":"recover_fork","state_dir":"/state","fork_attempt":"` + strings.Repeat("a", 64) + `","fork_thread":"parent","Read_Only":false}`,
	} {
		if _, err := decodeForkRecovery([]byte(raw)); err == nil {
			t.Fatal("accepted ambiguous recovery fields")
		}
	}
}

func TestPreparedForkProofCannotAcknowledgeUntilPromotionAndTokenCannotBeReused(t *testing.T) {
	workspace, state, attempt, claim := successfulRecoverableFork(t)
	proofDirectory := evidenceDirectory(state, claim.Directory)
	if _, err := allocateForkAttempt(state, workspace, attempt); err == nil {
		t.Fatal("reused successful attempt")
	}
	if err := os.RemoveAll(proofDirectory); err != nil {
		t.Fatal(err)
	}
	if _, err := allocateForkAttempt(state, workspace, attempt); err == nil {
		t.Fatal("reused retired attempt")
	}
	if _, err := os.Stat(forkUsedPath(state, claim.Directory)); err != nil {
		t.Fatal("retirement removed one-shot marker")
	}
	if messages := recoverForkFrame(t, state, attempt, "thread-fixture", false); messages[0].Status != "failure" {
		t.Fatal("recovered retired attempt")
	}
}

func TestFailedForkNeverPreparesRecoveryProof(t *testing.T) {
	workspace, state := forkEnvironment(t)
	request := inputMessage{Version: 1, Operation: "start", Prompt: "fork parent", StateDir: state}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if messages[len(messages)-1].Status != "success" {
		t.Fatal("seed failed")
	}
	t.Setenv(fixtureForkMode, "failure")
	attempt := strings.Repeat("d", 64)
	request.ForkThread = json.RawMessage(`"thread-fixture"`)
	request.ForkAttempt = json.RawMessage(`"` + attempt + `"`)
	messages = scriptedFork(t, request)
	if messages[len(messages)-1].Status != "failure" {
		t.Fatal("failed fork was not rejected")
	}
	if _, err := readForkProof(state, forkAttemptDirectory(workspace, attempt)); err == nil {
		t.Fatal("failed fork left a recovery proof")
	}
	if result := recoverFork(context.Background(), workspace, request); result.Status != "failure" {
		t.Fatal("recovered a failed fork")
	}
	if _, err := os.Stat(forkUsedPath(state, forkAttemptDirectory(workspace, attempt))); errors.Is(err, os.ErrNotExist) {
		t.Fatal("failed attempt can be reused")
	}
}

func TestForkProofIsPreparedBeforePromotionAndRecoversAfterPublicationCrash(t *testing.T) {
	workspace, state, attempt, claim := successfulRecoverableFork(t)
	path := claimPath(state, workspace, "thread-child")
	proofPath := filepath.Join(evidenceDirectory(state, claim.Directory), forkProofName)
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(proofPath); err != nil {
		t.Fatal(err)
	}
	a := adapter{state: state, forkAttempt: attempt, forkParent: "thread-fixture", policy: appserversupervisor.LifecyclePolicy{Workspace: workspace}}
	interrupted := errors.New("crash after proof preparation")
	_, err := publishSuccessorPrepared(path, claim, nil, func(staged idleClaim) error {
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatal("child was promoted before preparing proof")
		}
		if _, err := readIdle(path + ".successor"); err != nil {
			t.Fatal(err)
		}
		if err := a.prepareForkProof("thread-child", staged); err != nil {
			t.Fatal(err)
		}
		return interrupted
	})
	if !errors.Is(err, interrupted) {
		t.Fatal(err)
	}
	messages := recoverForkFrame(t, state, attempt, "thread-fixture", false)
	if messages[0].Status != "failure" {
		t.Fatal("PREPARED proof acknowledged a staged-only child")
	}
	if err := promoteSuccessor(path, appserversupervisor.SyncDirectory); err != nil {
		t.Fatal(err)
	}
	// No bridge terminal receipt or host commit follows this promotion. A new
	// local request must recover exactly the successful published generation.
	messages = recoverForkFrame(t, state, attempt, "thread-fixture", false)
	if len(messages) != 1 || messages[0].Status != "success" || messages[0].ID != attempt || messages[0].Thread != "thread-child" {
		t.Fatalf("publication crash lost child: %+v", messages)
	}
}

func TestForkAttemptRequiresPrivateParentDirectory(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX directory permissions")
	}
	workspace, state := forkEnvironment(t)
	parent := filepath.Dir(evidenceDirectory(state, "test"))
	if err := os.MkdirAll(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(parent, 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err := allocateForkAttempt(state, workspace, strings.Repeat("a", 64)); err == nil {
		t.Fatal("allocated a fork under a non-private directory")
	}
	if err := os.Chmod(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := allocateForkAttempt(state, workspace, strings.Repeat("b", 64)); err != nil {
		t.Fatal(err)
	}
}

func TestLocalOnlyBridgeRejectsProviderOperations(t *testing.T) {
	t.Setenv("DOCKPIPE_AGENTS_CODEX_LOCAL_ONLY", "1")
	t.Setenv("DOCKPIPE_AGENTS_CODEX_BIN", filepath.Join(t.TempDir(), "codex"))
	if _, err := codexExecutable(); err == nil {
		t.Fatal("local-only mode accepted a provider executable")
	}
}
