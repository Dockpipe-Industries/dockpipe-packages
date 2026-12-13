package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

var forkAttemptPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

const forkProofName = "fork-prepared.json"
const maxForkProofBytes = 8192

// forkPreparedProof is an immutable local success receipt prepared only after
// native completion and verified idle shutdown, before child claim promotion.
// It contains no prompt, provider message, attachment or authentication data.
type forkPreparedProof struct {
	Version        int    `json:"v"`
	State          string `json:"state"`
	Workspace      string `json:"workspace"`
	Attempt        string `json:"attempt"`
	Parent         string `json:"parent"`
	ReadOnly       bool   `json:"read_only"`
	Child          string `json:"child"`
	Directory      string `json:"directory"`
	Evidence       string `json:"evidence"`
	Model          string `json:"model"`
	Reasoning      string `json:"reasoning"`
	ClaimDigest    string `json:"claim_digest"`
	SnapshotDigest string `json:"snapshot_digest"`
	AuditDigest    string `json:"audit_digest"`
}

func (message inputMessage) forkAttemptID() (string, error) {
	if message.ForkAttempt == nil {
		return "", nil
	}
	var attempt string
	if message.ForkThread == nil || json.Unmarshal(message.ForkAttempt, &attempt) != nil || !forkAttemptPattern.MatchString(attempt) {
		return "", errors.New("invalid fork attempt")
	}
	return attempt, nil
}

// decodeForkRecovery accepts exactly the non-mutating local recovery envelope.
func decodeForkRecovery(line []byte) (inputMessage, error) {
	var empty inputMessage
	fields, err := uniqueRequestFields(line)
	if err != nil || len(fields) != 6 {
		return empty, errors.New("invalid fork recovery frame")
	}
	for _, key := range []string{"v", "op", "state_dir", "fork_attempt", "fork_thread", "read_only"} {
		if fields[key] == nil {
			return empty, errors.New("invalid fork recovery fields")
		}
	}
	request, err := decodeMessage(line)
	if err != nil || request.Version != 1 || request.Operation != "recover_fork" || request.StateDir == "" {
		return empty, errors.New("invalid fork recovery request")
	}
	if _, err := request.forkParentID(); err != nil {
		return empty, err
	}
	if _, err := request.forkAttemptID(); err != nil {
		return empty, err
	}
	return request, nil
}

func forkAttemptDirectory(workspace, attempt string) string {
	digest := sha256.Sum256([]byte("dockpipe.codex.fork-attempt.v1\x00" + workspace + "\x00" + attempt))
	return hex.EncodeToString(digest[:24])
}

func forkUsedPath(state, directory string) string {
	return filepath.Join(state, directory+".fork-used")
}

// allocateForkAttempt permanently burns a token before any provider work.
// The empty marker follows the same retention policy as stable claim locks.
func allocateForkAttempt(state, workspace, attempt string) (string, error) {
	directory := forkAttemptDirectory(workspace, attempt)
	marker, err := os.OpenFile(forkUsedPath(state, directory), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return "", err
	}
	err = errors.Join(marker.Sync(), marker.Close())
	if err != nil {
		return "", err
	}
	if err := appserversupervisor.SyncDirectory(state); err != nil {
		return "", err
	}
	attemptPath := evidenceDirectory(state, directory)
	if err := appserversupervisor.MakeStoreDirectory(filepath.Dir(attemptPath)); err != nil {
		return "", err
	}
	if err := checkForkDirectory(filepath.Dir(attemptPath)); err != nil {
		return "", err
	}
	if err := os.Mkdir(attemptPath, 0o700); err != nil {
		return "", err
	}
	if err := checkForkDirectory(attemptPath); err != nil {
		_ = os.Remove(attemptPath)
		return "", err
	}
	if err := appserversupervisor.SyncDirectory(filepath.Dir(attemptPath)); err != nil {
		_ = os.Remove(attemptPath)
		return "", err
	}
	return directory, nil
}

func forkEvidenceDigests(ctx context.Context, state string, claim idleClaim) (string, string, error) {
	root := evidenceDirectory(state, claim.Directory)
	snapshot, err := (appserversupervisor.FileSnapshotStore{Root: filepath.Join(root, "snapshots")}).Load(ctx, claim.Evidence)
	if err != nil {
		return "", "", err
	}
	audit, err := (appserversupervisor.FileAuditStore{Root: filepath.Join(root, "audit")}).Load(ctx, claim.Evidence)
	if err != nil {
		return "", "", err
	}
	snapshotDigest := sha256.Sum256(snapshot)
	auditDigest := sha256.Sum256(audit)
	return hex.EncodeToString(snapshotDigest[:]), hex.EncodeToString(auditDigest[:]), nil
}

func (a *adapter) prepareForkProof(child string, claim idleClaim) error {
	if a.forkParent == "" || child == "" || child == a.forkParent || claim.Directory != forkAttemptDirectory(a.policy.Workspace, a.forkAttempt) {
		return errors.New("fork receipt does not match child")
	}
	marker, err := privateForkFile(forkUsedPath(a.state, claim.Directory), 0)
	if err != nil {
		return err
	}
	if err := marker.Close(); err != nil {
		return err
	}
	digest, err := claimDigest(claim)
	if err != nil {
		return err
	}
	snapshot, audit, err := forkEvidenceDigests(context.Background(), a.state, claim)
	if err != nil {
		return err
	}
	proof := forkPreparedProof{
		Version: 1, State: "PREPARED", Workspace: a.policy.Workspace, Attempt: a.forkAttempt,
		Parent: a.forkParent, Child: child, ReadOnly: claim.ReadOnly, Directory: claim.Directory,
		Evidence: claim.Evidence, Model: claim.Model, Reasoning: claim.Reasoning,
		ClaimDigest: digest, SnapshotDigest: snapshot, AuditDigest: audit,
	}
	data, err := json.Marshal(proof)
	if err != nil || len(data) > maxForkProofBytes {
		return errors.Join(errors.New("fork proof exceeds its private storage bound"), err)
	}
	path := filepath.Join(evidenceDirectory(a.state, claim.Directory), forkProofName)
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	_, writeErr := file.Write(data)
	if writeErr == nil {
		writeErr = file.Sync()
	}
	closeErr := file.Close()
	if writeErr != nil || closeErr != nil {
		return errors.Join(writeErr, closeErr)
	}
	return appserversupervisor.SyncDirectory(filepath.Dir(path))
}

func privateForkFile(path string, maximum int64) (*os.File, error) {
	before, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !before.Mode().IsRegular() || before.Size() > maximum || (runtime.GOOS != "windows" && before.Mode().Perm()&0o077 != 0) {
		return nil, errors.New("invalid private fork receipt")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	opened, statErr := file.Stat()
	after, pathErr := os.Lstat(path)
	if statErr != nil || pathErr != nil || !os.SameFile(before, opened) || !os.SameFile(after, opened) {
		file.Close()
		return nil, errors.New("fork receipt changed")
	}
	return file, nil
}

func checkForkDirectory(path string) error {
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() || (runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0) {
		return errors.New("invalid fork proof directory")
	}
	return nil
}

func readForkProof(state, directory string) (forkPreparedProof, error) {
	var proof forkPreparedProof
	root := evidenceDirectory(state, directory)
	if err := checkForkDirectory(filepath.Dir(root)); err != nil {
		return proof, err
	}
	if err := checkForkDirectory(root); err != nil {
		return proof, err
	}
	marker, err := privateForkFile(forkUsedPath(state, directory), 0)
	if err != nil {
		return proof, err
	}
	marker.Close()
	file, err := privateForkFile(filepath.Join(root, forkProofName), maxForkProofBytes)
	if err != nil {
		return proof, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxForkProofBytes+1))
	if err != nil || len(data) > maxForkProofBytes {
		return proof, errors.New("oversized fork proof document")
	}
	fields, err := uniqueRequestFields(data)
	required := []string{
		"v", "state", "workspace", "attempt", "parent", "read_only", "child", "directory",
		"evidence", "model", "reasoning", "claim_digest", "snapshot_digest", "audit_digest",
	}
	if err != nil || len(fields) != len(required) {
		return proof, errors.New("invalid fork proof fields")
	}
	for _, key := range required {
		if fields[key] == nil {
			return proof, errors.New("missing fork proof field")
		}
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&proof) != nil || !errors.Is(decoder.Decode(new(json.RawMessage)), io.EOF) {
		return forkPreparedProof{}, errors.New("invalid fork proof document")
	}
	return proof, nil
}

// recoverFork only acknowledges the exact current published generation. It
// never promotes a stage, contacts Codex, adopts a parent, or replays a prompt.
func recoverFork(ctx context.Context, workspace string, request inputMessage) outputMessage {
	failure := terminal("failure", "The Codex fork child could not be recovered.")
	if info, err := os.Stat(request.StateDir); err != nil || !info.IsDir() {
		return failure
	}
	state, err := sessionDirectory(request.StateDir, workspace)
	if err != nil {
		return failure
	}
	attempt, err := request.forkAttemptID()
	if err != nil || attempt == "" {
		return failure
	}
	parent, err := request.forkParentID()
	if err != nil {
		return failure
	}
	directory := forkAttemptDirectory(workspace, attempt)
	proof, err := readForkProof(state, directory)
	if err != nil || proof.Version != 1 || proof.State != "PREPARED" || proof.Workspace != workspace ||
		proof.Attempt != attempt || proof.Parent != parent || proof.ReadOnly != request.ReadOnly ||
		!identifier.MatchString(proof.Child) || proof.Child == parent || proof.Directory != directory {
		return failure
	}
	path := claimPath(state, workspace, proof.Child)
	lock, err := acquireClaimLock(path + ".lock")
	if err != nil {
		return failure
	}
	defer lock.Close()
	claim, phase, err := locateIdle(path)
	if err != nil || phase != claimPublished || claim.Directory != directory || claim.Evidence != proof.Evidence ||
		claim.Model != proof.Model || claim.Reasoning != proof.Reasoning || claim.ReadOnly != proof.ReadOnly || claim.ThreadKey != filepath.Base(path) {
		return failure
	}
	digest, err := claimDigest(claim)
	if err != nil || digest != proof.ClaimDigest {
		return failure
	}
	snapshot, audit, err := forkEvidenceDigests(ctx, state, claim)
	if err != nil || snapshot != proof.SnapshotDigest || audit != proof.AuditDigest {
		return failure
	}
	if appserversupervisor.SyncDirectory(filepath.Dir(path)) != nil || appserversupervisor.SyncDirectory(evidenceDirectory(state, directory)) != nil || ctx.Err() != nil {
		return failure
	}
	return outputMessage{Type: "done", Status: "success", ID: attempt, Thread: proof.Child}
}
