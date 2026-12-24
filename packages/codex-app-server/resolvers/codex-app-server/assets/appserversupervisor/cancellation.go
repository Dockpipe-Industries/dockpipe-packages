package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

// CAS-08 keeps interruption protocol shapes private. A caller can only submit
// the existing provider-neutral intent; this package maps it to the exact
// active private turn and waits for the terminal confirmation.
var (
	ErrCancellationUnavailable     = errors.New("app server cancellation is unavailable")
	ErrCancellationRejected        = errors.New("app server cancellation was rejected")
	ErrCancellationTurnFinished    = errors.New("app server turn finished before interruption")
	ErrCancellationApprovalPending = errors.New("app server turn is awaiting an approval decision")
)

type pendingCancellation struct {
	intent                providersession.CancellationIntent
	interruptAcknowledged bool
	expired               bool
	timer                 *time.Timer
}

// Cancel requests interruption of exactly the active turn. Its successful
// return acknowledges delivery only: the session remains running until the
// correlated interrupted terminal notification is received.
func (s *Supervisor) Cancel(parent context.Context, intent providersession.CancellationIntent) error {
	started := time.Now()
	parent, cancel := context.WithTimeout(parent, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.interrupt.LockContext(parent) {
		return parent.Err()
	}
	defer s.lifecycleMu.interrupt.Unlock()
	if err := intent.Validate(); err != nil {
		return s.rejectCancellation(DisconnectCancellationRejected)
	}
	s.mu.Lock()
	client := s.client
	if s.finishedCancellationLocked(client, intent) {
		s.mu.Unlock()
		return ErrCancellationTurnFinished
	}
	if !s.ownsLifecycleClientLocked(client) || !s.lifecycle.active || s.lifecycle.cancellation != nil {
		s.mu.Unlock()
		return s.rejectCancellation(DisconnectEventOrdering)
	}
	expected := s.eventCorrelation(s.lifecycle.turnID, "")
	if intent.Session != s.session || intent.Correlation != expected {
		s.mu.Unlock()
		return s.rejectCancellation(DisconnectCorrelationMismatch)
	}
	if s.state == providersession.StateWaitingForApproval && s.lifecycle.pending != nil {
		s.mu.Unlock()
		return ErrCancellationApprovalPending
	}
	if ready := s.lifecycle.reviewInterruptReady; ready != nil {
		s.mu.Unlock()
		select {
		case <-ready:
		case <-parent.Done():
		}
		s.mu.Lock()
		if s.finishedCancellationLocked(client, intent) {
			s.mu.Unlock()
			return ErrCancellationTurnFinished
		}
		if parent.Err() != nil {
			s.mu.Unlock()
			s.fail(DisconnectRequestDeadline)
			return ErrCancellationUnavailable
		}
		if !s.ownsLifecycleClientLocked(client) || !s.lifecycle.active || s.lifecycle.reviewInterruptID == "" {
			s.mu.Unlock()
			return ErrCancellationUnavailable
		}
	}
	pending := &pendingCancellation{intent: intent}
	if s.initialization.StableWire && s.state == providersession.StateWaitingForUserInput {
		question := s.lifecycle.pending
		if question == nil || question.kind != pendingUserInput || question.decisionInFlight ||
			question.expired || !time.Now().Before(question.expiresAt) {
			s.mu.Unlock()
			return s.rejectCancellation(DisconnectEventOrdering)
		}
		// Stop owns this unanswered request now. Do not invent a reply,
		// or retain its prompt while waiting for the interrupt to finish.
		if question.timer != nil {
			question.timer.Stop()
		}
		requestID := question.providerID
		s.lifecycle.withdrawnQuestionID = &requestID
		s.lifecycle.pending = nil
		s.state = providersession.StateRunning
	}
	if s.state != providersession.StateRunning || s.lifecycle.pending != nil {
		s.mu.Unlock()
		return s.rejectCancellation(DisconnectEventOrdering)
	}
	interruptTurnID := s.lifecycle.turnID
	if s.lifecycle.reviewInterruptID != "" {
		interruptTurnID = s.lifecycle.reviewInterruptID
	}
	s.lifecycle.cancellation = pending
	s.sequence++
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventCancellationRequested, Correlation: intent.Correlation, Summary: "cancellation_requested", Cancellation: &intent}
	s.mu.Unlock()
	if reason := s.publishOrderedContext(parent, event, "cancellation", "accepted", "running", nil); reason != "" {
		return ErrCancellationUnavailable
	}

	if s.finishedCancellation(client, intent) {
		return ErrCancellationTurnFinished
	}
	applied := make(chan struct{})
	released := false
	defer func() {
		if !released {
			close(applied)
		}
	}()
	result, err := s.lifecycleRequestOrdered(parent, client, "turn/interrupt", map[string]any{"threadId": intent.Session.SessionID, "turnId": interruptTurnID}, applied)
	if err != nil {
		if s.finishedCancellation(client, intent) {
			return ErrCancellationTurnFinished
		}
		reason := client.failureReason()
		if errors.Is(err, errInterruptRejected) {
			reason = DisconnectProviderError
		} else if errors.Is(err, context.DeadlineExceeded) || parent.Err() != nil {
			reason = DisconnectRequestDeadline
		}
		s.fail(reason)
		return ErrCancellationUnavailable
	}
	if s.finishedCancellation(client, intent) {
		return ErrCancellationTurnFinished
	}
	threadID, turnID, risk, reason := projectInterrupt(result)
	if reason != "" || (threadID != "" && (threadID != intent.Session.SessionID || turnID != interruptTurnID)) {
		if reason == "" {
			reason = DisconnectCorrelationMismatch
		}
		return s.rejectCancellation(reason)
	}

	var riskEvent *providersession.Event
	s.mu.Lock()
	if !s.ownsLifecycleClientLocked(client) || s.lifecycle.cancellation != pending || !s.lifecycle.active ||
		s.lifecycle.turnID != intent.Correlation.InteractionID || (threadID != "" && s.lifecycle.threadID != threadID) {
		s.mu.Unlock()
		return s.rejectCancellation(DisconnectEventOrdering)
	}
	if risk {
		s.sequence++
		event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventProgress, Correlation: intent.Correlation, Summary: "background_process_risk_possible"}
		riskEvent = &event
	}
	s.mu.Unlock()
	if riskEvent != nil {
		if reason := s.publishOrderedContext(parent, *riskEvent, "cancellation", "delivered", "running", nil); reason != "" {
			return ErrCancellationUnavailable
		}
	}
	if !s.auditOperationContext(parent, "cancellation", "delivered", "running", "interrupt_delivered", intent.Correlation, started) {
		return ErrCancellationUnavailable
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.ownsLifecycleClientLocked(client) || s.lifecycle.cancellation != pending || !s.lifecycle.active {
		return ErrCancellationUnavailable
	}
	pending.interruptAcknowledged = true
	pending.timer = time.AfterFunc(s.deadlines.Request, func() { s.expireCancellation(intent.Correlation) })
	close(applied)
	released = true
	return nil
}

func (s *Supervisor) finishedCancellation(client *protocolClient, intent providersession.CancellationIntent) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.finishedCancellationLocked(client, intent)
}

func (s *Supervisor) finishedCancellationLocked(client *protocolClient, intent providersession.CancellationIntent) bool {
	turnID := s.lifecycle.lastFinishedTurn
	return s.ownsLifecycleClientLocked(client) && !s.lifecycle.active && turnID != "" &&
		intent.Session == s.session && intent.Correlation == s.eventCorrelation(turnID, "")
}

func (s *Supervisor) rejectCancellation(reason DisconnectReason) error {
	s.fail(reason)
	return ErrCancellationRejected
}

func (s *Supervisor) expireCancellation(correlation providersession.Correlation) {
	s.mu.Lock()
	pending := s.lifecycle.cancellation
	if s.state == providersession.StateDisconnected || pending == nil || pending.intent.Correlation != correlation || !pending.interruptAcknowledged || pending.expired {
		s.mu.Unlock()
		return
	}
	pending.expired = true
	s.mu.Unlock()
	s.fail(DisconnectRequestDeadline)
}

type interruptResponse struct {
	Thread struct {
		ID string `json:"id"`
	} `json:"thread"`
	Turn struct {
		ID     string `json:"id"`
		Status string `json:"status"`
	} `json:"turn"`
}

func projectInterrupt(result json.RawMessage) (string, string, bool, DisconnectReason) {
	if containsModelReroute(result) {
		return "", "", false, DisconnectModelRerouted
	}
	fields, ok := objectFields(result, "thread", "turn", "backgroundProcesses")
	if !ok {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	if len(fields["thread"]) == 0 && len(fields["turn"]) == 0 {
		return "", "", hasBackgroundProcessRisk(result), ""
	}
	if len(fields["thread"]) == 0 || len(fields["turn"]) == 0 {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	var response interruptResponse
	if json.Unmarshal(result, &response) != nil || !identifierPattern.MatchString(response.Thread.ID) || !identifierPattern.MatchString(response.Turn.ID) || response.Turn.Status != "inProgress" {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	return response.Thread.ID, response.Turn.ID, hasBackgroundProcessRisk(result), ""
}

func hasBackgroundProcessRisk(raw json.RawMessage) bool {
	var value any
	if json.Unmarshal(raw, &value) != nil {
		return false
	}
	var visit func(any) bool
	visit = func(current any) bool {
		switch typed := current.(type) {
		case map[string]any:
			for key, child := range typed {
				lower := strings.ToLower(key)
				if strings.Contains(lower, "background") && strings.Contains(lower, "process") && child != nil {
					return true
				}
				if visit(child) {
					return true
				}
			}
		case []any:
			for _, child := range typed {
				if visit(child) {
					return true
				}
			}
		}
		return false
	}
	return visit(value)
}

// terminalEventLocked accepts the exact final confirmation for a pending
// interruption. It is called with s.mu held and never retains provider data.
func (s *Supervisor) terminalEventLocked(params eventParams) (providersession.Event, DisconnectReason) {
	if !s.validTurnNotification(params) {
		return providersession.Event{}, eventMismatch(params.ThreadID != s.lifecycle.threadID || params.Turn.ID != s.lifecycle.turnID)
	}
	status := turnEventStatus(params.Turn.Status)
	if !validTurnTerminal(status) {
		return providersession.Event{}, DisconnectUnsupportedLifecycle
	}
	failedCompaction := status == "failed" && s.lifecycle.manualCompaction == compactionPending &&
		s.lifecycle.itemType == "contextCompaction"
	if (s.lifecycle.manualCompaction == compactionPending && status == "completed") ||
		(!s.lifecycle.turnNotified && status == "completed") ||
		(status == "completed" && s.lifecycle.review != noReview && s.lifecycle.review != reviewExited) ||
		((s.lifecycle.itemID != "" || s.lifecycle.pendingReasoning != "") && !failedCompaction && (s.lifecycle.cancellation == nil || status != "interrupted")) {
		return providersession.Event{}, DisconnectEventOrdering
	}
	turnID := s.lifecycle.turnID
	terminalClass := "none"
	if status == "failed" && len(params.Turn.Error) != 0 && classifyEventError(params.Turn.Error) == "unknown" {
		return providersession.Event{}, DisconnectUnsupportedEvent
	}
	if status == "failed" {
		terminalClass = classifyEventError(params.Turn.Error)
	}
	if status == "completed" && s.lifecycle.review == reviewExited && !hasReviewResult(s.completedTurnText) {
		status = "failed"
		terminalClass = "no_review_result"
	}
	s.lastNotification = "turn_" + status + "_" + terminalClass
	s.lifecycle.mcpServer, s.lifecycle.mcpTool = "", ""
	if s.lifecycle.manualCompaction != noCompaction {
		s.lifecycle.manualCompaction = noCompaction
		s.lifecycle.itemID = ""
		s.lifecycle.itemType = ""
	}
	if pending := s.lifecycle.cancellation; pending != nil {
		if pending.expired {
			return providersession.Event{}, DisconnectRequestDeadline
		}
		if status == "interrupted" && !pending.interruptAcknowledged {
			return providersession.Event{}, DisconnectEventOrdering
		}
		if pending.timer != nil {
			pending.timer.Stop()
		}
		s.lifecycle.cancellation = nil
		if status == "interrupted" {
			s.lifecycle.lastFinishedTurn = turnID
			s.lifecycle.turnID, s.lifecycle.active, s.lifecycle.steerable, s.lifecycle.turnNotified, s.lifecycle.itemID = "", false, false, false, ""
			s.lifecycle.clearReview()
			s.completedTurnText = ""
			s.state = providersession.StateCancelled
			s.sequence++
			return providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateCancelled, Correlation: pending.intent.Correlation, Summary: "cancelled"}, ""
		}
	}
	s.lifecycle.turnID, s.lifecycle.active, s.lifecycle.steerable, s.lifecycle.turnNotified = "", false, false, false
	s.lifecycle.clearReview()
	if status != "interrupted" {
		s.lifecycle.lastFinishedTurn = turnID
	}
	if status != "completed" {
		s.completedTurnText = ""
	}
	s.sequence++
	return providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventProgress, Correlation: s.eventCorrelation(turnID, ""), Summary: "turn_" + status}, ""
}
