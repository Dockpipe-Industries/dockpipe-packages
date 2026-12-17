package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	snapshotVersion  = 1
	maxSnapshotBytes = 4096
)

// SnapshotStore is package-local recovery storage. Its values are always the
// bounded JSON emitted by Supervisor; callers must not use it for RPC data.
type SnapshotStore interface {
	Load(context.Context, string) ([]byte, error)
	Save(context.Context, string, []byte) error
}

// FileSnapshotStore is a small atomic package-owned store. The root is chosen
// by the package runtime rather than derived from provider state.
type FileSnapshotStore struct{ Root string }

func (f FileSnapshotStore) Load(ctx context.Context, evidence string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	path, err := f.path(evidence)
	if err != nil {
		return nil, err
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxSnapshotBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) == 0 || len(data) > maxSnapshotBytes {
		return nil, errors.New("snapshot is not bounded")
	}
	return data, nil
}

func (f FileSnapshotStore) Save(ctx context.Context, evidence string, data []byte) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if len(data) == 0 || len(data) > maxSnapshotBytes {
		return errors.New("snapshot is not bounded")
	}
	if _, err := parseSnapshot(data, evidence); err != nil {
		return errors.New("snapshot is unsafe")
	}
	path, err := f.path(evidence)
	if err != nil {
		return err
	}
	if err := MakeStoreDirectory(filepath.Dir(path)); err != nil {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".tmp-*")
	if err != nil {
		return err
	}
	temporary := file.Name()
	if _, err = file.Write(data); err == nil {
		err = file.Sync()
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		_ = os.Remove(temporary)
		return err
	}
	if err := os.Rename(temporary, path); err != nil {
		_ = os.Remove(temporary)
		return err
	}
	return SyncDirectory(filepath.Dir(path))
}

func (f FileSnapshotStore) path(evidence string) (string, error) {
	if strings.TrimSpace(f.Root) == "" || len(evidence) == 0 || len(evidence) > 128 {
		return "", errors.New("safe recovery store root and evidence are required")
	}
	for _, character := range evidence {
		if !(character >= 'a' && character <= 'z' || character >= 'A' && character <= 'Z' || character >= '0' && character <= '9' || character == '-' || character == '_' || character == '.') {
			return "", errors.New("recovery evidence is unsafe")
		}
	}
	sum := sha256.Sum256([]byte(evidence))
	return filepath.Join(filepath.Clean(f.Root), hex.EncodeToString(sum[:])+".json"), nil
}

type recoverySnapshot struct {
	Version              int                        `json:"version"`
	Evidence             string                     `json:"evidence"`
	Session              providersession.SessionRef `json:"session"`
	Policy               string                     `json:"policy_fingerprint"`
	Lifecycle            string                     `json:"lifecycle_class"`
	Process              string                     `json:"prior_process_incarnation"`
	Connection           string                     `json:"prior_connection"`
	EventCursor          uint64                     `json:"event_cursor"`
	NextCursor           uint64                     `json:"next_event_cursor"`
	SafeSummary          string                     `json:"safe_summary"`
	PersistenceConfirmed bool                       `json:"persistence_confirmed"`
}

func (s *Supervisor) persistIdle(eventCursor uint64) DisconnectReason {
	return s.persistIdleContext(context.Background(), eventCursor)
}

// persistIdleContext carries caller cancellation through storage without holding
// the state lock; a queued turn or changed selection invalidates the snapshot.
func (s *Supervisor) persistIdleContext(parent context.Context, eventCursor uint64) DisconnectReason {
	s.mu.RLock()
	if s.store == nil {
		s.mu.RUnlock()
		return ""
	}
	if s.lifecycle.threadStatus == "idle" && (s.lifecycle.startPending || s.lifecycle.active || s.lifecycle.turnID != "" || s.lifecycle.itemID != "" || s.lifecycle.pending != nil || s.lifecycle.cancellation != nil) {
		s.mu.RUnlock()
		return ""
	}
	if !s.idleSnapshotEligibleLocked(eventCursor) {
		s.mu.RUnlock()
		return DisconnectPersistenceFailure
	}
	policyKey, selectedPolicyKey := s.lifecycle.policyKey, s.lifecycle.selectedPolicyKey
	snapshot := recoverySnapshot{Version: snapshotVersion, Evidence: s.recoveryEvidence, Session: s.session, Policy: hex.EncodeToString(policyKey[:]), Lifecycle: "idle", Process: s.processRef, Connection: s.connectionRef, EventCursor: eventCursor, NextCursor: eventCursor + 1, SafeSummary: "thread_idle"}
	store, journal, requestTimeout := s.store, s.audit, s.deadlines.Request
	s.mu.RUnlock()

	data, err := json.Marshal(snapshot)
	if err != nil || len(data) == 0 || len(data) > maxSnapshotBytes {
		return DisconnectPersistenceFailure
	}
	if journal == nil {
		return DisconnectAuditFailure
	}
	ctx, cancel := context.WithTimeout(parent, requestTimeout)
	defer cancel()
	record := AuditRecord{Version: auditSchemaVersion, Operation: "persistence", Outcome: "accepted", Lifecycle: "idle", Summary: "thread_idle", Session: snapshot.Session, Progress: auditProgress(eventCursor), Latency: "none"}
	if err := journal.append(ctx, record); err != nil {
		return DisconnectAuditFailure
	}
	if err := store.Save(ctx, snapshot.Evidence, data); err != nil {
		return DisconnectPersistenceFailure
	}
	if !s.ownsIdleSnapshot(snapshot, policyKey, selectedPolicyKey) {
		return DisconnectPersistenceFailure
	}
	record.Outcome = "completed"
	if err := journal.append(ctx, record); err != nil {
		return DisconnectAuditFailure
	}
	if !s.ownsIdleSnapshot(snapshot, policyKey, selectedPolicyKey) {
		return DisconnectPersistenceFailure
	}
	// A readable audit replacement may still have failed its directory sync.
	// Publish eligibility separately, only after the append confirms durability.
	snapshot.PersistenceConfirmed = true
	data, err = json.Marshal(snapshot)
	if err != nil || len(data) == 0 || len(data) > maxSnapshotBytes {
		return DisconnectPersistenceFailure
	}
	if err := store.Save(ctx, snapshot.Evidence, data); err != nil {
		return DisconnectPersistenceFailure
	}
	if !s.ownsIdleSnapshot(snapshot, policyKey, selectedPolicyKey) {
		return DisconnectPersistenceFailure
	}

	return ""
}

// idleSnapshotEligibleLocked requires the state lock and performs no storage I/O.
func (s *Supervisor) idleSnapshotEligibleLocked(cursor uint64) bool {
	return s.state != providersession.StateDisconnected && s.lifecycle.threadStatus == "idle" && !s.lifecycle.startPending && !s.lifecycle.active && s.lifecycle.turnID == "" && s.lifecycle.itemID == "" && s.lifecycle.pending == nil && s.lifecycle.cancellation == nil && s.lifecycle.policyKey != [sha256.Size]byte{} && cursor != 0 && cursor == s.sequence
}

func (s *Supervisor) ownsIdleSnapshot(snapshot recoverySnapshot, policyKey, selectedPolicyKey [sha256.Size]byte) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.idleSnapshotEligibleLocked(snapshot.EventCursor) && s.recoveryEvidence == snapshot.Evidence && s.session == snapshot.Session && s.processRef == snapshot.Process && s.connectionRef == snapshot.Connection && s.lifecycle.policyKey == policyKey && s.lifecycle.selectedPolicyKey == selectedPolicyKey
}

func parseSnapshot(data []byte, evidence string) (recoverySnapshot, error) {
	var snapshot recoverySnapshot
	if len(data) == 0 || len(data) > maxSnapshotBytes || json.Unmarshal(data, &snapshot) != nil {
		return recoverySnapshot{}, errors.New("invalid snapshot")
	}
	if snapshot.Version != snapshotVersion || snapshot.Evidence != evidence || snapshot.Lifecycle != "idle" || snapshot.SafeSummary != "thread_idle" || snapshot.EventCursor == 0 || snapshot.NextCursor != snapshot.EventCursor+1 {
		return recoverySnapshot{}, errors.New("unsupported snapshot")
	}
	if err := validateSupervisorSession(snapshot.Session); err != nil || !validID(snapshot.Process) || !validID(snapshot.Connection) || len(snapshot.Policy) != sha256.Size*2 {
		return recoverySnapshot{}, errors.New("unsafe snapshot")
	}
	if _, err := hex.DecodeString(snapshot.Policy); err != nil {
		return recoverySnapshot{}, errors.New("unsafe snapshot")
	}
	return snapshot, nil
}

var ErrRecoveryRejected = errors.New("app server recovery was rejected")

// RecoverBaseline revalidates the exact saved model and non-expanding policy
// against a fresh initialized child before adopting the previously verified
// idle thread. It never continues an active turn.
func (s *Supervisor) RecoverBaseline(ctx context.Context, request providersession.RecoveryRequest, policy LifecyclePolicy) (LifecycleReference, providersession.EffectivePolicySnapshot, error) {
	return s.recover(ctx, request, policy, true)
}

func (s *Supervisor) recover(ctx context.Context, request providersession.RecoveryRequest, policy LifecyclePolicy, allowIdleShutdown bool) (LifecycleReference, providersession.EffectivePolicySnapshot, error) {
	if !s.reserveStartup() {
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	if err := request.Validate(); err != nil || policy.validate() != nil {
		s.recoveryRequired("recovery_invalid")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.mu.RLock()
	fresh, configured, expected := !s.initialized, s.store != nil, s.session
	process, connection := s.processRef, s.connectionRef
	s.mu.RUnlock()
	if !fresh || !configured || request.Session != expected {
		s.recoveryRequired("recovery_invalid")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	data, err := s.store.Load(ctx, request.RecoveryEvidence)
	if err != nil {
		s.recoveryRequired("snapshot_missing")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	snapshot, err := parseSnapshot(data, request.RecoveryEvidence)
	policyKey := policy.key()
	if err != nil || !snapshot.PersistenceConfirmed || snapshot.Session != request.Session || snapshot.Policy != hex.EncodeToString(policyKey[:]) || snapshot.Process == process || snapshot.Connection == connection {
		s.recoveryRequired("snapshot_rejected")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	if s.audit == nil {
		s.recoveryRequired("audit_rejected")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	recoveredCursor := snapshot.EventCursor
	if allowIdleShutdown {
		recoveredCursor, err = s.audit.recoverCursorAfterIdleShutdown(ctx, request.RecoveryEvidence, snapshot.Session, snapshot.EventCursor, providersession.Correlation{ProcessIncarnationID: snapshot.Process, ConnectionID: snapshot.Connection})
	} else {
		err = s.audit.recoverCursor(ctx, request.RecoveryEvidence, snapshot.Session, snapshot.EventCursor, providersession.Correlation{ProcessIncarnationID: snapshot.Process, ConnectionID: snapshot.Connection})
	}
	if err != nil {
		s.recoveryRequired("audit_rejected")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.mu.Lock()
	if s.state == providersession.StateDisconnected || snapshot.Process == s.processRef || snapshot.Connection == s.connectionRef {
		s.mu.Unlock()
		s.recoveryRequired("snapshot_rejected")
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.sequence, s.recoveryEvidence = recoveredCursor, request.RecoveryEvidence
	s.published.Store(s.sequence)
	s.mu.Unlock()
	if err := s.startReserved(ctx, false); err != nil {
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	effective, err := s.selectRecoveryPolicy(ctx, policy)
	if errors.Is(err, ErrReadOnlyVersion) {
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, errors.Join(ErrRecoveryRejected, ErrReadOnlyVersion)
	}
	if err != nil {
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		s.fail(reason)
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.mu.Lock()
	if s.state == providersession.StateDisconnected || s.lifecycle.threadID != "" {
		s.mu.Unlock()
		s.fail(DisconnectEventOrdering)
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.lifecycle.readOnly = policy.Sandbox == providerSandboxReadOnly
	s.lifecycle.threadID, s.lifecycle.policyKey, s.lifecycle.selectedPolicyKey, s.lifecycle.threadStatus, s.lifecycle.threadNotified = snapshot.Session.SessionID, policyKey, resolved.key, "", true
	s.lifecycle.declaredRoots = map[string]bool{}
	for _, root := range policy.WritableRoots {
		s.lifecycle.declaredRoots[filepath.Clean(root)] = true
	}
	s.mu.Unlock()
	client, ready := s.lifecycleReady()
	if !ready {
		s.fail(DisconnectLifecycleRejected)
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	params := resolved.policy.params()
	params["threadId"], params["includeTurns"] = snapshot.Session.SessionID, false
	method := "thread/read"
	if s.initialization.StableWire {
		method = "thread/resume"
		params = resolved.policy.stableThreadParams()
		params["threadId"] = snapshot.Session.SessionID
	}
	applied := make(chan struct{})
	defer close(applied)
	result, err := s.lifecycleRequestOrdered(ctx, client, method, params, applied)
	if err != nil {
		s.fail(client.failureReason())
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	if containsModelReroute(result) {
		reason = DisconnectModelRerouted
	} else if s.initialization.StableWire {
		reason = checkStableThreadPolicy(result, policy, snapshot.Session.SessionID, true)
	} else {
		reason = projectIdleReconciliation(result, snapshot.Session.SessionID)
	}
	if reason != "" {
		s.fail(reason)
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	var restoredUsageTurn string
	if s.initialization.StableWire {
		restoredUsageTurn = latestUsageTurn(result)
	}
	s.mu.Lock()
	if s.state == providersession.StateDisconnected || s.session != snapshot.Session || s.lifecycle.active || s.lifecycle.pending != nil || s.lifecycle.cancellation != nil || s.lifecycle.selectedPolicyKey != resolved.key {
		s.mu.Unlock()
		s.fail(DisconnectEventOrdering)
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	s.lifecycle.threadStatus = "idle"
	s.lifecycle.restoredUsageTurn = restoredUsageTurn
	s.mu.Unlock()
	if !s.emitContext(ctx, providersession.StateReady, "recovered_idle", "recovery", "completed") {
		return LifecycleReference{}, providersession.EffectivePolicySnapshot{}, ErrRecoveryRejected
	}
	return s.lifecycleReference(""), effective, nil
}

// Codex can report prior usage from the last completed turn on resume,
// including when a later compaction was interrupted.
func latestUsageTurn(result json.RawMessage) string {
	var history struct {
		Thread struct {
			Turns []struct {
				ID     string `json:"id"`
				Status string `json:"status"`
			} `json:"turns"`
		} `json:"thread"`
	}
	if json.Unmarshal(result, &history) != nil || len(history.Thread.Turns) == 0 {
		return ""
	}
	for index := len(history.Thread.Turns) - 1; index >= 0; index-- {
		turn := history.Thread.Turns[index]
		if !validID(turn.ID) || !validTurnTerminal(turn.Status) {
			return ""
		}
		if turn.Status == "completed" {
			return turn.ID
		}
	}
	return ""
}

// selectRecoveryPolicy owns the new child until recovery succeeds. Cancellation
// from the normal policy selector therefore requires local teardown here.
func (s *Supervisor) selectRecoveryPolicy(ctx context.Context, policy LifecyclePolicy) (providersession.EffectivePolicySnapshot, error) {
	effective, err := s.SelectAgentPolicy(ctx, policy)
	if err != nil {
		s.fail(DisconnectLifecycleRejected)
	}
	return effective, err
}

// Recover reselects the persisted effective policy on a fresh child and requires
// the exact retained idle cursor. It never accepts a subsequent shutdown suffix.
func (s *Supervisor) Recover(ctx context.Context, request providersession.RecoveryRequest, policy LifecyclePolicy) (LifecycleReference, error) {
	reference, _, err := s.recover(ctx, request, policy, false)
	return reference, err
}

// VerifyIdleContinuation proves that this incarnation committed idle evidence and
// subsequently completed an orderly local shutdown. It does not imply turn success
// and never updates or consumes the durable evidence used by a future supervisor.
func (s *Supervisor) VerifyIdleContinuation(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	select {
	case <-s.shutdownDone:
	default:
		return errors.New("idle continuation requires completed shutdown")
	}
	select {
	case <-s.disconnectPublished:
	case <-ctx.Done():
		return ctx.Err()
	}
	s.mu.RLock()
	store, journal := s.store, s.audit
	evidence, session := s.recoveryEvidence, s.session
	process, connection := s.processRef, s.connectionRef
	orderly := s.state == providersession.StateDisconnected && s.shutdownErr == nil && !s.record.Forced && s.record.ExitSuccessful && !s.record.RequestedAt.IsZero() && !s.record.ExitedAt.IsZero() && !s.record.ExitedAt.Before(s.record.RequestedAt)
	s.mu.RUnlock()
	if !orderly || store == nil || journal == nil {
		return errors.New("idle continuation shutdown is not confirmed")
	}
	data, err := store.Load(ctx, evidence)
	if err != nil {
		return err
	}
	snapshot, err := parseSnapshot(data, evidence)
	if err != nil || !snapshot.PersistenceConfirmed || snapshot.Session != session || snapshot.Process != process || snapshot.Connection != connection {
		return errors.New("idle continuation snapshot is not current")
	}
	candidate := newAuditJournal(session, evidence, journal.store)
	cursor, err := candidate.recoverCursorAfterIdleShutdown(ctx, evidence, session, snapshot.EventCursor, providersession.Correlation{ProcessIncarnationID: process, ConnectionID: connection})
	if err != nil || cursor != snapshot.NextCursor {
		return errors.New("idle continuation lacks clean shutdown evidence")
	}
	return nil
}

func projectIdleReconciliation(result json.RawMessage, expectedThread string) DisconnectReason {
	if containsModelReroute(result) {
		return DisconnectModelRerouted
	}
	var response struct {
		Thread struct {
			ID     string `json:"id"`
			Status string `json:"status"`
		} `json:"thread"`
	}
	if json.Unmarshal(result, &response) != nil || !validID(response.Thread.ID) || response.Thread.ID != expectedThread {
		return DisconnectCorrelationMismatch
	}
	if response.Thread.Status != "idle" {
		return DisconnectUnsupportedLifecycle
	}
	return ""
}

func (s *Supervisor) recoveryRequired(summary string) {
	s.mu.Lock()
	stdin, stdout := s.stdin, s.stdout
	s.stdin, s.stdout = nil, nil
	s.client = nil
	s.clearPrivateStateLocked()
	s.state, s.sequence = providersession.StateDisconnected, s.sequence+1
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventRecoveryRequired, Summary: summary}
	s.mu.Unlock()
	if stdin != nil {
		_ = stdin.Close()
	}
	if stdout != nil {
		_ = stdout.Close()
	}
	s.publish(event, "recovery", "rejected", "disconnected")
	s.startShutdown()
}
