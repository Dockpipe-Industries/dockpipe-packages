package appserversupervisor

import (
	"context"
	"encoding/json"
)

type compactionStage uint8

const (
	noCompaction compactionStage = iota
	compactionPending
	compactionFinished
)

// StartCompactionWithClaim requests a native context summary on the selected
// thread. It can contact the provider, so a current write claim is mandatory.
func (s *Supervisor) StartCompactionWithClaim(ctx context.Context, reference LifecycleReference,
	policy LifecyclePolicy, beforeWrite func() error,
) (LifecycleReference, error) {
	if !s.initialization.ManualCompaction || beforeWrite == nil {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	return s.startTurn(ctx, reference, policy, turnStartInput{compact: true}, beforeWrite)
}

// Codex 0.144.1 can send the post-compaction context estimate in last.totalTokens
// without any corresponding model counters. It is not a usage receipt.
func compactionEstimate(usage tokenUsage) bool {
	last := usage.Last
	if last.TotalTokens == nil || *last.TotalTokens == 0 {
		return false
	}
	for _, count := range []*uint64{last.InputTokens, last.OutputTokens, last.CachedInputTokens, last.ReasoningOutputTokens} {
		if count == nil || *count != 0 {
			return false
		}
	}
	return true
}

type compactionWait struct {
	ready   chan struct{}
	applied chan struct{}
}

// The empty RPC acknowledgement and turn/started can arrive in either order.
// Keep the reader parked at the second frame until the bounded queue has
// been replayed against the native turn ID.
func (s *Supervisor) compactionStart(ctx context.Context, client *protocolClient,
	result json.RawMessage, applied *chan struct{},
) (string, DisconnectReason) {
	if _, ok := objectFields(result); !ok {
		return "", DisconnectUnsupportedLifecycle
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.ownsLifecycleClientLocked(client) {
		return "", DisconnectLifecycleRejected
	}
	if !s.hasCompactionStartLocked() {
		wait := &compactionWait{ready: make(chan struct{}), applied: make(chan struct{})}
		s.lifecycle.compactionWait = wait
		close(*applied)
		*applied = wait.applied
		s.mu.Unlock()
		select {
		case <-wait.ready:
		case <-ctx.Done():
		case <-client.done:
		}
		s.mu.Lock()
		s.lifecycle.compactionWait = nil
		if ctx.Err() != nil {
			return "", DisconnectRequestDeadline
		}
	}

	for _, frame := range s.lifecycle.earlyNotifications {
		if frame.method != turnStartedNotification {
			continue
		}
		var params eventParams
		if json.Unmarshal(frame.raw, &params) != nil || !validID(params.Turn.ID) ||
			params.ThreadID != s.lifecycle.threadID || params.Turn.ID == s.lifecycle.lastFinishedTurn {
			return "", DisconnectCorrelationMismatch
		}
		if turnEventStatus(params.Turn.Status) != "inProgress" {
			return "", DisconnectUnsupportedLifecycle
		}
		return params.Turn.ID, ""
	}
	return "", DisconnectEventOrdering
}

func (s *Supervisor) hasCompactionStartLocked() bool {
	for _, frame := range s.lifecycle.earlyNotifications {
		if frame.method == turnStartedNotification {
			return true
		}
	}
	return false
}
