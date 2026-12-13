package appserversupervisor

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

const maxForkParentPages = 32

// ErrForkRejected indicates that the supervisor could not verify the parent
// evidence, parent state, or returned fork. Callers must not start a prompt
// without a successfully adopted child reference.
var ErrForkRejected = errors.New("Codex could not verify the requested thread fork")

// ForkThread creates a durable native child from a verified idle parent.
// The caller must hold the parent's idle claim for the duration of the call
// and supply separate evidence for this supervisor's new child. The parent's
// snapshot and audit are read but never consumed or replaced.
func (s *Supervisor) ForkThread(ctx context.Context,
	policy LifecyclePolicy,
	parent providersession.RecoveryRequest,
) (LifecycleReference, error) {
	return s.ForkThreadAt(ctx, policy, parent, "")
}

// ForkThreadAt accepts a selection from InspectForkPoints. An empty selection
// uses the latest history, without an additional transcript read.
func (s *Supervisor) ForkThreadAt(ctx context.Context, policy LifecyclePolicy, parent providersession.RecoveryRequest, point string) (LifecycleReference, error) {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.initialization.StableWire || parent.Validate() != nil || !validID(parent.Session.SessionID) {
		return LifecycleReference{}, ErrForkRejected
	}
	if !s.lifecycleMu.LockContext(ctx) {
		return LifecycleReference{}, errors.Join(ErrForkRejected, ctx.Err())
	}
	defer s.lifecycleMu.Unlock()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return LifecycleReference{}, errors.Join(ErrForkRejected, s.rejectLifecycle(reason))
	}
	policy = resolved.policy
	s.mu.RLock()
	client := s.client
	ready := s.ownsLifecycleClientLocked(client) && s.lifecycle.threadID == "" &&
		s.session.Provider == parent.Session.Provider && s.session != parent.Session &&
		s.recoveryEvidence != parent.RecoveryEvidence
	s.mu.RUnlock()
	if !ready || !s.verifyForkParentEvidence(ctx, parent, policy) {
		return LifecycleReference{}, errors.Join(ErrForkRejected, ctx.Err())
	}

	parentID := parent.Session.SessionID
	if err := s.verifyNativeForkParent(ctx, client, policy.Workspace, parentID); err != nil {
		return LifecycleReference{}, errors.Join(ErrForkRejected, ctx.Err())
	}
	if !s.ownsLifecycleClient(client) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	params := policy.stableThreadParams()
	params["threadId"] = parentID
	params["ephemeral"] = false
	var expected []string
	if point != "" {
		raw, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{
			"threadId": parentID, "includeTurns": true,
		})
		if err != nil {
			return LifecycleReference{}, errors.Join(ErrForkRejected, err)
		}
		thread, err := scopedInspectionThread(raw, policy.Workspace, parentID)
		if err != nil || !inactiveThreadActionStatus(thread.Status) {
			return LifecycleReference{}, ErrForkRejected
		}
		history, err := inspectForkHistory(thread.Turns, policy.Workspace, parentID)
		index, found := history.positions[point]
		if err != nil || !found {
			return LifecycleReference{}, ErrForkRejected
		}
		expected = history.ids[:index+1]
		params["lastTurnId"] = history.ids[index]
	}
	config, _ := params["config"].(map[string]any)
	if config == nil {
		config = make(map[string]any)
		params["config"] = config
	}
	config["model_reasoning_effort"] = policy.ReasoningEffort

	applied := make(chan struct{})
	defer close(applied)
	result, err := s.lifecycleRequestOrdered(ctx, client, "thread/fork", params, applied)
	if err != nil {
		if !errors.Is(err, ErrClaimRejected) {
			s.fail(client.failureReason())
		}
		return LifecycleReference{}, errors.Join(ErrForkRejected, err)
	}
	childID, reason := projectForkThread(result, policy, parentID)
	if reason != "" {
		return LifecycleReference{}, errors.Join(ErrForkRejected, s.rejectLifecycle(reason))
	}
	// The ordered reply gate holds notifications until adoption completes.
	var history struct {
		Thread struct {
			Turns json.RawMessage `json:"turns"`
		} `json:"thread"`
	}
	if json.Unmarshal(result, &history) != nil {
		return LifecycleReference{}, errors.Join(ErrForkRejected, s.rejectLifecycle(DisconnectMalformedEnvelope))
	}
	turns, ok := copiedTurnIDs(history.Thread.Turns)
	if !ok || (point != "" && len(turns) != len(expected)) {
		return LifecycleReference{}, errors.Join(ErrForkRejected, s.rejectLifecycle(DisconnectUnsupportedLifecycle))
	}
	ids := make(map[string]bool, len(turns))
	for index, turn := range turns {
		if point != "" && expected[index] != turn.ID {
			return LifecycleReference{}, errors.Join(ErrForkRejected, s.rejectLifecycle(DisconnectCorrelationMismatch))
		}
		ids[turn.ID] = true
	}
	reference, err := s.adoptStartedThread(ctx, client, resolved, childID, started)
	if err != nil {
		return reference, err
	}
	s.mu.Lock()
	s.lifecycle.copiedUsageTurns = ids
	s.mu.Unlock()
	return reference, nil
}

// verifyForkParentEvidence checks the prior durable checkpoint without using
// the live journal or adopting the parent's recovery sequence.
func (s *Supervisor) verifyForkParentEvidence(ctx context.Context, parent providersession.RecoveryRequest, policy LifecyclePolicy) bool {
	s.mu.RLock()
	store, journal := s.store, s.audit
	process, connection := s.processRef, s.connectionRef
	s.mu.RUnlock()
	if store == nil || journal == nil {
		return false
	}
	data, err := store.Load(ctx, parent.RecoveryEvidence)
	if err != nil {
		return false
	}
	snapshot, err := parseSnapshot(data, parent.RecoveryEvidence)
	policyKey := policy.key()
	if err != nil || !snapshot.PersistenceConfirmed || snapshot.Session != parent.Session ||
		snapshot.Policy != hex.EncodeToString(policyKey[:]) || snapshot.Process == process || snapshot.Connection == connection {
		return false
	}
	previous := newAuditJournal(parent.Session, parent.RecoveryEvidence, journal.store)
	incarnation := providersession.Correlation{ProcessIncarnationID: snapshot.Process, ConnectionID: snapshot.Connection}
	cursor, err := previous.recoverCursorAfterIdleShutdown(ctx, parent.RecoveryEvidence, parent.Session, snapshot.EventCursor, incarnation)
	return err == nil && cursor == snapshot.NextCursor
}

// verifyNativeForkParent checks active catalog membership because thread/read
// does not expose archive state. The follow-up read verifies the exact parent
// is inactive without requesting its history.
func (s *Supervisor) verifyNativeForkParent(ctx context.Context, client *protocolClient, workspace, parentID string) error {
	request := InspectionRequest{Section: InspectThreads}
	seenCursors := make(map[string]bool)
	var cursor string
	for pageIndex := 0; pageIndex < maxForkParentPages; pageIndex++ {
		page, err := s.inspectThreadList(ctx, client, workspace, request, cursor)
		if err != nil {
			return err
		}
		for _, option := range page.Options {
			if option.ID == parentID {
				metadata, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{
					"threadId": parentID, "includeTurns": false,
				})
				if err != nil {
					return err
				}
				thread, err := scopedInspectionThread(metadata, workspace, parentID)
				if err != nil || !inactiveInspectionThread(thread) {
					return ErrForkRejected
				}
				return nil
			}
		}
		cursor = page.NextCursor
		if cursor == "" || seenCursors[cursor] {
			break
		}
		seenCursors[cursor] = true
	}
	return ErrForkRejected
}

func projectForkThread(result json.RawMessage, policy LifecyclePolicy, parentID string) (string, DisconnectReason) {
	if containsModelReroute(result) {
		return "", DisconnectModelRerouted
	}
	var reply struct {
		Cwd             string          `json:"cwd"`
		ReasoningEffort *string         `json:"reasoningEffort"`
		Sandbox         json.RawMessage `json:"sandbox"`
		Thread          json.RawMessage `json:"thread"`
	}
	if !utf8.Valid(result) || !uniqueJSONObjectKeys(result, "thread", "cwd", "model", "modelProvider", "reasoningEffort", "approvalPolicy", "approvalsReviewer", "sandbox") ||
		json.Unmarshal(result, &reply) != nil ||
		!nestedObjectFields(reply.Sandbox, "type", "writableRoots", "networkAccess", "excludeSlashTmp", "excludeTmpdirEnvVar") {
		return "", DisconnectUnsupportedLifecycle
	}
	var child struct {
		ID           string          `json:"id"`
		Cwd          string          `json:"cwd"`
		ForkedFromID string          `json:"forkedFromId"`
		Ephemeral    *bool           `json:"ephemeral"`
		Status       json.RawMessage `json:"status"`
		Provider     *string         `json:"modelProvider"`
	}
	if !uniqueJSONObjectKeys(reply.Thread, "id", "cwd", "forkedFromId", "ephemeral", "status", "turns", "modelProvider") ||
		json.Unmarshal(reply.Thread, &child) != nil || !validID(child.ID) || child.ID == parentID || child.ForkedFromID != parentID {
		return "", DisconnectCorrelationMismatch
	}
	if child.Ephemeral == nil || *child.Ephemeral || !nestedObjectFields(child.Status, "type") || threadStatus(child.Status) != "idle" {
		return "", DisconnectUnsupportedLifecycle
	}
	if reply.Cwd != policy.Workspace || child.Cwd != policy.Workspace ||
		(child.Provider != nil && *child.Provider != policy.ModelProvider) ||
		(reply.ReasoningEffort != nil && *reply.ReasoningEffort != policy.ReasoningEffort) {
		return "", DisconnectPolicyMismatch
	}
	if reason := checkStableThreadPolicy(result, policy, child.ID, false); reason != "" {
		return "", reason
	}
	return child.ID, ""
}
