package appserversupervisor

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

// CAS-06 accepts only the notification subset below. Provider frames remain
// transient. Normalized events extract only opaque identifiers and allow-listed
// status classes. The first-consumer seam may retain one bounded completed
// agent message or review in memory; it never enters events, audit, or recovery state.
const (
	maxSafeEventCounter       uint64 = 100_000_000
	maxCompletedTurnTextBytes        = 256 * 1024
)

const terminalInteraction = "item/commandExecution/terminalInteraction"

type eventParams struct {
	ProcessID string          `json:"processId"`
	Stdin     *string         `json:"stdin"`
	ThreadID  string          `json:"threadId"`
	TurnID    string          `json:"turnId"`
	ItemID    string          `json:"itemId"`
	Delta     string          `json:"delta"`
	Message   *string         `json:"message"`
	RequestID json.RawMessage `json:"requestId"`
	Status    json.RawMessage `json:"status"`
	Thread    struct {
		ID string `json:"id"`
	} `json:"thread"`
	Turn struct {
		ID     string          `json:"id"`
		Status json.RawMessage `json:"status"`
		Error  json.RawMessage `json:"error"`
	} `json:"turn"`
	Item struct {
		ID               string            `json:"id"`
		Type             string            `json:"type"`
		Status           string            `json:"status"`
		Text             string            `json:"text"`
		Review           string            `json:"review"`
		Changes          []json.RawMessage `json:"changes"`
		ProcessID        string            `json:"processId"`
		AggregatedOutput string            `json:"aggregatedOutput"`
		ExitCode         *int              `json:"exitCode"`
	} `json:"item"`
	Warning     json.RawMessage   `json:"warning"`
	Error       json.RawMessage   `json:"error"`
	TokenUsage  tokenUsage        `json:"tokenUsage"`
	Plan        []planStep        `json:"plan"`
	Explanation string            `json:"explanation"`
	Diff        string            `json:"diff"`
	Changes     []json.RawMessage `json:"changes"`
}

type tokenUsage struct {
	TotalTokens        *uint64             `json:"totalTokens"`
	Last               tokenUsageBreakdown `json:"last"`
	Total              tokenUsageBreakdown `json:"total"`
	ModelContextWindow *uint64             `json:"modelContextWindow"`
}

type tokenUsageBreakdown struct {
	CachedInputTokens     *uint64 `json:"cachedInputTokens"`
	InputTokens           *uint64 `json:"inputTokens"`
	OutputTokens          *uint64 `json:"outputTokens"`
	ReasoningOutputTokens *uint64 `json:"reasoningOutputTokens"`
	TotalTokens           *uint64 `json:"totalTokens"`
}

// handleNotification returns a safe disconnect reason rather than an error so
// the protocol client can apply its one-shot fail-closed shutdown path.
func (s *Supervisor) handleNotification(method string, raw json.RawMessage) DisconnectReason {
	return s.handleNotificationContext(context.Background(), method, raw)
}

// A thread notification cannot establish the outcome of an unfinished turn.
// Only attribute the disconnect to a thread loss for the active local thread.
func (s *Supervisor) threadLossReason(method string, raw json.RawMessage) DisconnectReason {
	fields, ok := objectFields(raw, "threadId")
	var threadID string
	if !ok || json.Unmarshal(fields["threadId"], &threadID) != nil || !validID(threadID) {
		return DisconnectMalformedEnvelope
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || !s.lifecycle.active || s.state == providersession.StateDisconnected {
		return DisconnectLifecycleRejected
	}
	if threadID != s.lifecycle.threadID {
		return DisconnectCorrelationMismatch
	}
	if method == "thread/deleted" {
		return DisconnectThreadDeleted
	}
	return DisconnectThreadClosed
}

// Classify an already rejected notification for recovery guidance only.
// Never accept a native worker as an Agents run or project its private payload.
func (s *Supervisor) rejectedNativeDelegation(method string, raw json.RawMessage) bool {
	if !s.initialization.StableWire || (method != "item/started" && method != "item/completed") {
		return false
	}
	fields, ok := objectFields(raw, notificationFields(method)...)
	if !ok {
		return false
	}
	item, ok := objectFields(fields["item"], "id", "type", "senderThreadId", "receiverThreadIds",
		"status", "tool", "agentsStates", "model", "prompt", "reasoningEffort")
	if !ok {
		return false
	}
	var params eventParams
	var sender string
	if json.Unmarshal(raw, &params) != nil || params.Item.Type != "collabAgentToolCall" ||
		!validID(params.Item.ID) || json.Unmarshal(item["senderThreadId"], &sender) != nil || sender != params.ThreadID {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.started && s.initialized && s.state != providersession.StateDisconnected && s.validActiveTurn(params)
}

// OrderingContext contains only fixed protocol categories, never payloads or IDs.
func (s *Supervisor) OrderingContext() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.orderingContext
}

func (s *Supervisor) handleNotificationContext(ctx context.Context, method string, raw json.RawMessage) DisconnectReason {
	reason := s.applyNotification(ctx, method, raw)
	if reason == DisconnectEventOrdering {
		s.mu.Lock()
		if s.orderingContext == "" {
			active := "none"
			if s.lifecycle.itemID != "" {
				active = itemClass(s.lifecycle.itemType)
			}
			if s.lifecycle.pendingReasoning != "" {
				active += "+reasoning"
			}
			s.orderingContext = notificationClass(method) + "/" + s.lastNotification + " active=" + active
		}
		s.mu.Unlock()
	}
	return reason
}

func (s *Supervisor) applyNotification(ctx context.Context, method string, raw json.RawMessage) DisconnectReason {
	if ctx.Err() != nil {
		return DisconnectRequestDeadline
	}
	s.mu.Lock()
	s.lastNotification = notificationClass(method)
	s.mu.Unlock()
	if method == "item/started" || method == "item/completed" {
		var probe struct {
			Item struct {
				Type string `json:"type"`
			} `json:"item"`
		}
		if json.Unmarshal(raw, &probe) == nil {
			s.mu.Lock()
			s.lastNotification = "item_" + itemClass(probe.Item.Type)
			s.mu.Unlock()
		}
	}
	if len(raw) == 0 || !json.Valid(raw) {
		return DisconnectMalformedEnvelope
	}
	if s.initialization.StableWire && (method == "account/updated" || method == "account/login/completed") {
		return s.accountNoticeReason(method, raw)
	}
	if s.initialization.StableWire && (method == "thread/closed" || method == "thread/deleted") {
		return s.threadLossReason(method, raw)
	}
	if s.initialization.RateLimitAlert && method == accountRateLimitsNotification {
		// Account notices have no turn identity. Never use them as lifecycle
		// evidence, usage counts or input to a worker budget.
		if !reportsRateLimit(raw) {
			return ""
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.started && s.initialized && s.state != providersession.StateDisconnected &&
			(s.lifecycle.active || s.lifecycle.startPending) && s.activitySink != nil {
			s.mu.Unlock()
			s.activitySink(TransientActivity{RateLimitReached: true})
			s.mu.Lock()
		}
		return ""
	}
	if s.initialization.StableWire && s.initialization.ToolProgress && (method == "model/safetyBuffering/updated" || method == "model/verification") {
		if buffered, reason := s.receiveEarlyNotification(method, raw); buffered || reason != "" {
			return reason
		}
		return s.handleModelNotice(method, raw)
	}
	if s.initialization.StableWire && s.initialization.ToolProgress && (method == autoReviewStarted || method == autoReviewCompleted) {
		if buffered, reason := s.receiveEarlyNotification(method, raw); buffered || reason != "" {
			return reason
		}
		return s.handleAutoReview(method, raw)
	}
	if s.initialization.StableWire && s.initialization.ToolProgress && (method == "hook/started" || method == "hook/completed") {
		if buffered, reason := s.receiveEarlyNotification(method, raw); buffered || reason != "" {
			return reason
		}
		return s.handleHookNotification(method, raw)
	}
	if s.initialization.ToolProgress && method == mcpStartupNotification {
		return s.handleMCPStartup(raw)
	}
	if s.initialization.ToolProgress && method == globalWarningNotification {
		return s.handleProviderWarning(method, raw)
	}
	if s.initialization.StableWire && method == guardianWarningNotification {
		return s.handleProviderWarning(method, raw)
	}
	if method == remoteControlStatusNotification && s.initialization.StableWire && s.initialization.ToolProgress && !s.initialization.inspectionOnly {
		return s.handleRemoteStatus(raw)
	}
	if method == windowsSetupNotification && s.initialization.StableWire && s.initialization.ToolProgress && !s.initialization.inspectionOnly {
		return s.handleWindowsSetupNotice(raw)
	}
	if method == skillsChangedNotification && s.initialization.StableWire && s.initialization.ToolProgress && !s.initialization.inspectionOnly {
		return s.handleConfigurationNotice(method, raw)
	}
	if s.initialization.StableWire && (method == "configWarning" || method == "deprecationNotice" || method == windowsWarningNotification) {
		return s.handleConfigurationNotice(method, raw)
	}
	if s.initialization.StableWire && (method == "thread/goal/cleared" ||
		method == "thread/goal/updated" && s.initialization.GoalProgress) {
		if s.initialization.GoalProgress {
			if buffered, reason := s.receiveEarlyNotification(method, raw); buffered || reason != "" {
				return reason
			}
		}
		return s.handleGoalNotification(method, raw)
	}
	if !notificationShapeAllowed(method, raw) {
		if s.rejectedNativeDelegation(method, raw) {
			return DisconnectNativeDelegation
		}
		return DisconnectUnsupportedEvent
	}
	var params eventParams
	if json.Unmarshal(raw, &params) != nil {
		return DisconnectMalformedEnvelope
	}
	if method == "item/started" || method == "item/completed" {
		s.mu.Lock()
		s.lastNotification = "item_" + itemClass(params.Item.Type)
		s.mu.Unlock()
	}
	if containsModelReroute(raw) {
		return DisconnectModelRerouted
	}
	// A resume can restore a context estimate. A history-inclusive fork
	// may restore copied usage before the first live turn. Consume each
	// once before buffering early prompt events.
	if s.initialization.StableWire && method == "thread/tokenUsage/updated" {
		s.mu.Lock()
		sameThread := !s.lifecycle.active && params.ThreadID == s.lifecycle.threadID
		resumed := sameThread && params.TurnID != "" && params.TurnID == s.lifecycle.restoredUsageTurn
		restored := resumed || sameThread && s.lifecycle.copiedUsageTurns[params.TurnID]
		if restored {
			s.lifecycle.restoredUsageTurn = ""
			s.lifecycle.copiedUsageTurns = nil
			if resumed && compactionEstimate(params.TokenUsage) {
				s.lifecycle.restoredEstimate = *params.TokenUsage.Last.TotalTokens
				s.mu.Unlock()
				return ""
			}
		}
		s.mu.Unlock()
		if restored {
			total, valid := tokenUsageTotal(params.TokenUsage)
			if !valid || total == 0 || total > maxSafeEventCounter {
				return DisconnectUnsupportedEvent
			}
			return ""
		}
	}
	if method == "thread/status/changed" {
		s.mu.RLock()
		parent := s.lifecycle.detachedParent
		s.mu.RUnlock()
		if parent != "" && params.ThreadID == parent {
			// Resuming the parent may report idle before the review reply.
			// This is never evidence of the child's idle state.
			if threadStatus(params.Status) != "idle" {
				return DisconnectEventOrdering
			}
			return ""
		}
	}
	if method == terminalInteraction {
		if !s.initialization.StableWire || params.Stdin == nil || !validID(params.ProcessID) {
			return DisconnectUnsupportedEvent
		}
		// Only retain whether input was sent, even in the pre-acknowledgement queue.
		if *params.Stdin != "" {
			*params.Stdin = "sent"
		}
		var err error
		raw, err = json.Marshal(map[string]string{
			"threadId": params.ThreadID, "turnId": params.TurnID, "itemId": params.ItemID,
			"processId": params.ProcessID, "stdin": *params.Stdin,
		})
		if err != nil {
			return DisconnectMalformedEnvelope
		}
	}
	if s.initialization.StableWire && params.Item.Type == "userMessage" {
		// An echoed image can exceed the entire pre-acknowledgement queue.
		// Keep only correlation and lifecycle fields after shape validation.
		var err error
		raw, err = json.Marshal(map[string]any{
			"threadId": params.ThreadID, "turnId": params.TurnID,
			"item": map[string]string{"id": params.Item.ID, "type": params.Item.Type, "status": params.Item.Status},
		})
		if err != nil {
			return DisconnectMalformedEnvelope
		}
	}
	earlyToolProgress := s.initialization.ToolProgress &&
		(method == "item/mcpToolCall/progress" || method == "thread/compacted" || method == "error")
	if earlyToolProgress || isEarlyTurnNotification(method) || s.initialization.StableWire && method == "turn/completed" {
		if buffered, reason := s.receiveEarlyNotification(method, raw); buffered || reason != "" {
			return reason
		}
	}
	if !s.initialization.StableWire && (method == "item/started" || method == "item/completed") {
		if reason, discarded := s.discardEarlyUserMessage(method, raw); discarded {
			return reason
		}
	}
	if method == "serverRequest/resolved" {
		return s.handleServerRequestResolved(params)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || s.state == providersession.StateDisconnected || s.lifecycle.threadID == "" {
		return DisconnectLifecycleRejected
	}
	if s.lifecycle.pending != nil {
		if method != "thread/status/changed" || !validID(params.ThreadID) || params.ThreadID != s.lifecycle.threadID {
			return DisconnectEventOrdering
		}
		status := threadStatus(params.Status)
		if !validThreadStatus(status) {
			return DisconnectUnsupportedLifecycle
		}
		if status != s.lifecycle.threadStatus && !validThreadTransition(s.lifecycle.threadStatus, status) {
			return DisconnectEventOrdering
		}
		if s.lifecycle.startPending && status == "idle" {
			s.lifecycle.deferredIdle = s.lifecycle.deferredIdle || s.lifecycle.lastFinishedTurn != ""
			return ""
		}
		if s.initialization.StableWire && s.lifecycle.active && status == "idle" {
			s.lifecycle.deferredIdle = true
			return ""
		}
		s.lifecycle.deferredIdle = false
		s.lifecycle.threadStatus = status
		return ""
	}
	var summary string
	var correlation providersession.Correlation
	persistIdle := false
	var activity TransientActivity
	var terminalText string
	var commandProgress bool
	switch method {
	case "thread/started":
		if !validID(params.Thread.ID) {
			return DisconnectMalformedEnvelope
		}
		if params.Thread.ID != s.lifecycle.threadID {
			return DisconnectCorrelationMismatch
		}
		if s.lifecycle.threadNotified || s.lifecycle.turnID != "" {
			return DisconnectEventOrdering
		}
		s.lifecycle.threadNotified = true
		summary, correlation = "thread_started", s.eventCorrelation("", "")
	case "thread/status/changed":
		if !validID(params.ThreadID) {
			return DisconnectMalformedEnvelope
		}
		if params.ThreadID != s.lifecycle.threadID {
			return DisconnectCorrelationMismatch
		}
		status := threadStatus(params.Status)
		if !validThreadStatus(status) {
			s.lastNotification = "thread_status_" + threadStatusShape(params.Status)
			return DisconnectUnsupportedLifecycle
		}
		if !s.lifecycle.threadNotified {
			if (status != "active" && status != "notLoaded") || s.lifecycle.threadStatus != "" {
				return DisconnectEventOrdering
			}
			s.lifecycle.threadNotified = true
		} else if status == s.lifecycle.threadStatus {
			if status == "active" {
				s.lifecycle.deferredIdle = false
			}
			return ""
		}
		if s.lifecycle.threadStatus != "" && !validThreadTransition(s.lifecycle.threadStatus, status) {
			return DisconnectEventOrdering
		}
		if s.lifecycle.startPending && status == "idle" {
			s.lifecycle.deferredIdle = s.lifecycle.deferredIdle || s.lifecycle.lastFinishedTurn != ""
			return ""
		}
		if s.initialization.StableWire && s.lifecycle.active && status == "idle" {
			s.lifecycle.deferredIdle = true
			return ""
		}
		s.lifecycle.deferredIdle = false
		s.lifecycle.threadStatus = status
		summary, correlation = threadStatusSummary(status), s.eventCorrelation("", "")
		if status == "idle" {
			persistIdle = true
		}
	case "turn/started":
		isReview := s.lifecycle.review != noReview
		if !isReview && !s.validTurnNotification(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.Turn.ID != s.lifecycle.turnID)
		}
		if turnEventStatus(params.Turn.Status) != "inProgress" {
			return DisconnectUnsupportedLifecycle
		}
		if isReview {
			if reason := s.assignReviewInterruptLocked(params); reason != "" {
				return reason
			}
		} else if s.lifecycle.turnNotified || s.lifecycle.itemID != "" {
			return DisconnectEventOrdering
		}
		s.lifecycle.turnNotified = true
		summary, correlation = "turn_started", s.eventCorrelation(s.lifecycle.turnID, "")
	case "item/started":
		if !s.validActiveTurn(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID)
		}
		if !validID(params.Item.ID) {
			return DisconnectMalformedEnvelope
		}
		if !validItemType(params.Item.Type) {
			return DisconnectUnsupportedEvent
		}
		if !validItemStarted(params.Item.Type, params.Item.Status) {
			return DisconnectUnsupportedLifecycle
		}
		if s.lifecycle.manualCompaction != noCompaction && (!s.lifecycle.turnNotified ||
			s.lifecycle.manualCompaction != compactionPending || params.Item.Type != "contextCompaction") {
			return DisconnectEventOrdering
		}
		if params.Item.Type == reviewEnterItem && s.lifecycle.review != reviewPending ||
			params.Item.Type == reviewExitItem && s.lifecycle.review != reviewEntered {
			return DisconnectEventOrdering
		}
		// Codex suppresses assistant completion while the reviewer is
		// active. A new item can retire that draft, but never an active tool.
		replacesReviewDraft := s.lifecycle.review == reviewEntered && s.lifecycle.itemType == "agentMessage" &&
			params.Item.ID != s.lifecycle.itemID
		if s.lifecycle.pendingReasoning != "" {
			return DisconnectEventOrdering
		}
		if s.lifecycle.itemID != "" && !replacesReviewDraft {
			// A structured response can open while the preceding reasoning
			// item is closing. Keep both IDs bound until their own completions.
			if !s.lifecycle.structuredReview || s.lifecycle.itemType != "reasoning" ||
				params.Item.Type != "agentMessage" || params.Item.ID == s.lifecycle.itemID {
				return DisconnectEventOrdering
			}
			s.lifecycle.pendingReasoning = s.lifecycle.itemID
		}
		// The native mode entry can precede turn/started for a review.
		if params.Item.Type != reviewEnterItem {
			s.lifecycle.turnNotified = true
		}
		s.lifecycle.itemID = params.Item.ID
		s.lifecycle.itemType = params.Item.Type
		if params.Item.Type == "mcpToolCall" && s.initialization.StableWire {
			s.lifecycle.mcpServer, s.lifecycle.mcpTool = mcpChoiceOrigin(raw)
		}
		s.lifecycle.commandProcess = params.Item.ProcessID
		s.lifecycle.commandWaiting = false
		s.lifecycle.commandEndedWithCR = false
		s.lifecycle.commandReported = false
		s.lifecycle.itemChanges = nil
		if s.initialization.StableWire && params.Item.Type == "fileChange" && len(raw) <= 2*maxTransientToolBytes {
			s.lifecycle.itemChanges = projectFileChanges(params.Item.Changes)
		}
		s.lifecycle.itemStreamed = false
		activity.Tool = transientToolLabel(params.Item.Type)
		if s.initialization.ToolProgress {
			if params.Item.Type == "contextCompaction" {
				activity.Tool = "Compacting context"
			} else if activity.Tool != "" {
				activity.Tool += " · Requested"
			}
		}
		if s.terminalSink != nil && params.Item.Type == "commandExecution" {
			terminalText = "\n[Command started]\n"
		}
		summary, correlation = "item_started", s.eventCorrelation(s.lifecycle.turnID, params.Item.ID)
	case "item/updated":
		if !s.validActiveItem(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID || params.Item.ID != s.lifecycle.itemID)
		}
		if !validItemType(params.Item.Type) || params.Item.Type == reviewEnterItem || params.Item.Type == reviewExitItem {
			return DisconnectUnsupportedEvent
		}
		if !validItemStarted(params.Item.Type, params.Item.Status) {
			return DisconnectUnsupportedLifecycle
		}
		summary, correlation = "item_progress", s.eventCorrelation(s.lifecycle.turnID, s.lifecycle.itemID)
	case "item/completed":
		if id := s.lifecycle.pendingReasoning; id != "" && params.Item.ID == id {
			if !s.validActiveTurn(params) {
				return DisconnectCorrelationMismatch
			}
			if params.Item.Type != "reasoning" || !validItemCompleted("reasoning", params.Item.Status, true) {
				return DisconnectUnsupportedLifecycle
			}
			s.lifecycle.pendingReasoning = ""
			summary, correlation = "item_completed", s.eventCorrelation(s.lifecycle.turnID, id)
			break
		}
		if !s.validActiveItem(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID || params.Item.ID != s.lifecycle.itemID)
		}
		if !validItemType(params.Item.Type) {
			return DisconnectUnsupportedEvent
		}
		if params.Item.Type != s.lifecycle.itemType || !validItemCompleted(params.Item.Type, params.Item.Status, s.initialization.StableWire) {
			return DisconnectUnsupportedLifecycle
		}
		if s.terminalSink != nil && params.Item.Type == "commandExecution" {
			terminalText = terminalCompletion(params, s.lifecycle.itemStreamed)
		}
		if label := transientToolLabel(params.Item.Type); s.initialization.ToolProgress && label != "" {
			switch params.Item.Status {
			case "completed":
				activity.Tool = label + " · Completed"
			case "failed":
				activity.Tool = label + " · Failed"
			case "declined":
				activity.Tool = label + " · Declined"
			}
		}
		switch params.Item.Type {
		case "contextCompaction":
			if s.lifecycle.manualCompaction == compactionPending {
				s.lifecycle.manualCompaction = compactionFinished
			} else if s.initialization.ToolProgress {
				s.lifecycle.compactionNoticeTurn = params.TurnID
				activity.Tool = "Context compacted"
			}
		case reviewEnterItem:
			s.lifecycle.review = reviewEntered
		case reviewExitItem:
			s.lifecycle.review = reviewExited
			s.completedTurnText = params.Item.Review
		case "plan":
			// Experimental deltas can disagree with the completed plan.
			// Only the final text belongs in a literal, read-only preview.
			if s.initialization.StableWire && s.initialization.ToolProgress {
				if params.Item.Status == "failed" {
					activity.Tool = "Plan failed"
					break
				}
				const heading = "Plan update\n"
				text := params.Item.Text
				if validToolText(text, maxTransientToolBytes-len(heading)) && strings.TrimSpace(text) != "" {
					activity.Tool = heading + text
				} else {
					activity.Tool = "Plan completed · Preview unavailable"
				}
			}
		case "agentMessage":
			if !validAssistantText(params.Item.Text) {
				return DisconnectUnsupportedEvent
			}
			if s.lifecycle.review == noReview {
				s.completedTurnText = params.Item.Text
				if !s.lifecycle.itemStreamed {
					activity.Delta = params.Item.Text
				}
			}
		}
		itemID := s.lifecycle.itemID
		s.lifecycle.itemID = ""
		s.lifecycle.itemType = ""
		s.lifecycle.mcpServer, s.lifecycle.mcpTool = "", ""
		s.lifecycle.commandProcess = ""
		s.lifecycle.itemChanges = nil
		summary, correlation = "item_completed", s.eventCorrelation(s.lifecycle.turnID, itemID)
	case terminalInteraction:
		if !s.validDelta(params) || params.ProcessID != s.lifecycle.commandProcess {
			return DisconnectCorrelationMismatch
		}
		if s.lifecycle.itemType != "commandExecution" {
			return DisconnectUnsupportedEvent
		}
		waiting := *params.Stdin == ""
		if waiting && s.lifecycle.commandWaiting {
			return ""
		}
		s.lifecycle.commandWaiting = waiting
		commandProgress = waiting
		if s.terminalSink != nil {
			if waiting {
				terminalText = "\n[Waiting for command]\n"
			} else {
				terminalText = "\n[Provider sent input]\n"
			}
		}
		summary, correlation = "item_progress", s.eventCorrelation(s.lifecycle.turnID, s.lifecycle.itemID)
	case "item/agentMessage/delta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded", "item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/mcpToolCall/progress", "item/plan/delta":
		if id := s.lifecycle.pendingReasoning; id != "" && params.ItemID == id {
			if !s.validActiveTurn(params) {
				return DisconnectCorrelationMismatch
			}
			switch method {
			case "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded":
				// Correlate the progress event without retaining its content.
			default:
				return DisconnectUnsupportedEvent
			}
			summary, correlation = "item_progress", s.eventCorrelation(s.lifecycle.turnID, id)
			break
		}
		if !s.validDelta(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID || params.ItemID != s.lifecycle.itemID)
		}
		switch method {
		case "item/plan/delta":
			if s.lifecycle.itemType != "plan" {
				return DisconnectUnsupportedEvent
			}
			// Report progress once without retaining tentative plan text.
			if s.initialization.StableWire && s.initialization.ToolProgress && params.Delta != "" && !s.lifecycle.itemStreamed {
				activity.Tool = "Drafting plan"
				s.lifecycle.itemStreamed = true
			}
		case "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded":
			if s.lifecycle.itemType != "reasoning" {
				return DisconnectUnsupportedEvent
			}
			// Project only the first sign of progress. Neither raw reasoning
			// nor summary fragments belong in assistant text or tool labels.
			hasProgress := method == "item/reasoning/summaryPartAdded" || params.Delta != ""
			if s.initialization.ToolProgress && hasProgress && !s.lifecycle.itemStreamed {
				activity.Tool = "Reasoning in progress"
				s.lifecycle.itemStreamed = true
			}
		}
		if method == "item/fileChange/outputDelta" && s.lifecycle.itemType != "fileChange" {
			return DisconnectUnsupportedEvent
		}
		if method == "item/mcpToolCall/progress" && s.initialization.ToolProgress {
			if s.lifecycle.itemType != "mcpToolCall" || params.Message == nil {
				return DisconnectUnsupportedEvent
			}
			// Never copy server-supplied progress into the transcript. One
			// marker per call also bounds output for chatty tools.
			if !s.lifecycle.itemStreamed && *params.Message != "" {
				activity.Tool = "MCP tool call · Progress reported"
				s.lifecycle.itemStreamed = true
			}
		}
		if method == "item/commandExecution/outputDelta" {
			if s.lifecycle.itemType != "commandExecution" {
				return DisconnectUnsupportedEvent
			}
			commandProgress = params.Delta != ""
			if s.terminalSink != nil && params.Delta != "" {
				terminalText = params.Delta
				// A trailing CR was already displayed as a line break.
				if s.lifecycle.commandEndedWithCR {
					terminalText = strings.TrimPrefix(terminalText, "\n")
				}
				// New output ends a group of polls. A split CRLF's second
				// byte alone does not mean the command made progress.
				if terminalText != "" {
					s.lifecycle.commandWaiting = false
				}
				s.lifecycle.commandEndedWithCR = strings.HasSuffix(terminalText, "\r")
				s.lifecycle.itemStreamed = true
			}
		}
		if method == "item/agentMessage/delta" {
			if s.lifecycle.itemType != "agentMessage" || !validAssistantText(params.Delta) {
				return DisconnectUnsupportedEvent
			}
			if s.lifecycle.review == noReview {
				activity.Delta = params.Delta
				s.lifecycle.itemStreamed = s.lifecycle.itemStreamed || params.Delta != ""
			}
		}
		summary, correlation = "item_progress", s.eventCorrelation(s.lifecycle.turnID, s.lifecycle.itemID)
	case "item/fileChange/patchUpdated":
		if !s.initialization.StableWire || !s.validDelta(params) || s.lifecycle.itemType != "fileChange" {
			return DisconnectUnsupportedEvent
		}
		s.lifecycle.itemChanges = nil
		if len(raw) <= 2*maxTransientToolBytes {
			s.lifecycle.itemChanges = projectFileChanges(params.Changes)
		}
		// Refresh the approval scope on every revision, even after the
		// first notice. Never expose patch contents through progress.
		if s.initialization.ToolProgress && !s.lifecycle.itemStreamed {
			s.lifecycle.itemStreamed = true
			return s.publishTransientUpdateLocked(TransientActivity{Tool: "File change · Patch updated"})
		}
		return ""
	case "thread/compacted":
		if !s.initialization.ToolProgress || !s.initialization.StableWire {
			return DisconnectUnsupportedEvent
		}
		if !s.validActiveTurn(params) {
			return DisconnectCorrelationMismatch
		}
		// The deprecated notice has no item ID. An active compaction must
		// still finish through its own correlated item/completed event.
		if s.lifecycle.manualCompaction != noCompaction || s.lifecycle.itemType == "contextCompaction" || s.lifecycle.compactionNoticeTurn == params.TurnID {
			return ""
		}
		s.lifecycle.compactionNoticeTurn = params.TurnID
		return s.publishTransientUpdateLocked(TransientActivity{Tool: "Context compacted"})
	case "turn/plan/updated", "turn/diff/updated":
		if !s.initialization.StableWire || !s.validActiveTurn(params) {
			return DisconnectUnsupportedEvent
		}
		if method == "turn/plan/updated" {
			activity.Tool = projectPlan(params.Explanation, params.Plan)
		} else {
			// Each notification replaces the previous patch. Keep the heading
			// even if the body cannot be shown so an older edit expires.
			activity.Tool = "Diff update\n"
			if validToolText(params.Diff, maxTransientToolBytes) {
				activity.Tool += params.Diff
			}
		}
		return s.publishTransientUpdateLocked(activity)
	case "thread/tokenUsage/updated":
		if !s.validActiveTurn(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID)
		}
		if compactionEstimate(params.TokenUsage) && (s.lifecycle.manualCompaction != noCompaction ||
			s.lifecycle.restoredEstimate == *params.TokenUsage.Last.TotalTokens) {
			return ""
		}
		total, valid := tokenUsageTotal(params.TokenUsage)
		if !valid || total == 0 || total > maxSafeEventCounter {
			return DisconnectUnsupportedEvent
		}
		if total < s.lifecycle.tokenTotal {
			return DisconnectEventOrdering
		}
		s.lifecycle.tokenTotal = total
		activity.UsageTotalOnly = params.TokenUsage.TotalTokens != nil
		activity.InputTokens = params.TokenUsage.Last.InputTokens
		activity.OutputTokens = params.TokenUsage.Last.OutputTokens
		activity.CachedInputTokens = params.TokenUsage.Last.CachedInputTokens
		activity.ReasoningOutputTokens = params.TokenUsage.Last.ReasoningOutputTokens
		if window := params.TokenUsage.ModelContextWindow; window != nil && *window > 0 {
			activity.ModelContextWindow = window
		}
		// Keep the last-call display counters separate from the cumulative
		// thread snapshot. Each component is bounded by maxSafeEventCounter.
		counts := params.TokenUsage.Total
		if counts.InputTokens != nil && counts.OutputTokens != nil {
			tokens := *counts.InputTokens + *counts.OutputTokens
			activity.ThreadTokens = &tokens
		}
		summary, correlation = safeTokenSummary(total), s.eventCorrelation(s.lifecycle.turnID, "")
	case "warning":
		if !s.validActiveTurn(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID)
		}
		if classifyWarning(params.Warning) == "unclassified" {
			return DisconnectUnsupportedEvent
		}
		if s.lifecycle.warningNotified {
			return DisconnectEventOrdering
		}
		s.lifecycle.warningNotified = true
		summary, correlation = "warning_"+classifyWarning(params.Warning), s.eventCorrelation(s.lifecycle.turnID, "")
	case "error":
		if !s.validActiveTurn(params) {
			return eventMismatch(params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID)
		}
		repeating, valid := providerErrorWillRepeat(raw)
		if !valid {
			return DisconnectMalformedEnvelope
		}
		if s.lifecycle.cancellation != nil && !repeating {
			return DisconnectProviderError
		}
		if s.lifecycle.errorCount >= 16 {
			return DisconnectEventOrdering
		}
		classification := classifyEventError(params.Error)
		if classification == "unknown" {
			return DisconnectUnsupportedEvent
		}
		s.lifecycle.errorCount++
		if s.initialization.ToolProgress {
			label := providerErrorLabel(classification, repeating, params.Error)
			if label != s.lifecycle.lastErrorLabel {
				activity.Tool = label
				s.lifecycle.lastErrorLabel = label
			}
		}
		summary, correlation = "error_"+classification, s.eventCorrelation(s.lifecycle.turnID, "")
	case "turn/completed":
		event, reason := s.terminalEventLocked(params)
		if reason != "" {
			return reason
		}
		var completedText *string
		if event.Summary == "turn_completed" {
			result := s.completedTurnText
			completedText = &result
			s.completedTurnText = ""
		}
		s.mu.Unlock()
		if reason := s.publishOrderedEvent(ctx, event, "event", "completed", auditLifecycle(s.State()), nil, completedText); reason != "" {
			s.mu.Lock()
			return reason
		}
		s.mu.Lock()
		idleEvent, idleDone := s.reserveDeferredIdleLocked()
		if idleDone == nil {
			return ""
		}
		s.mu.Unlock()
		reason = s.publishIdle(ctx, idleEvent, idleDone)
		s.mu.Lock()
		return reason
	default:
		return DisconnectUnsupportedEvent
	}
	// A poll can show progress before any output arrives. Keep it separate
	// from itemStreamed so completion can still supply the full preview.
	if commandProgress && s.initialization.ToolProgress && !s.lifecycle.commandReported {
		activity.Tool = "Command execution · In progress"
		s.lifecycle.commandReported = true
	}
	if persistIdle {
		event, done := s.reserveIdleLocked()
		s.mu.Unlock()
		reason := s.publishIdle(ctx, event, done)
		s.mu.Lock()
		return reason
	}
	s.sequence++
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventProgress, Correlation: correlation, Summary: summary}
	s.mu.Unlock()
	reason := s.publishOrderedContext(ctx, event, "event", "completed", auditLifecycle(s.State()), func() DisconnectReason {
		if s.activitySink != nil && activity.hasValue() {
			s.activitySink(activity)
		}
		if terminalText != "" {
			emitTerminal(s.terminalSink, terminalText)
		}
		return ""
	})
	s.mu.Lock()
	return reason
}

// reserveDeferredIdleLocked retains the prior turn's idle evidence while a
// new start is pending. A definite no-write result can release that evidence.
func (s *Supervisor) reserveDeferredIdleLocked() (providersession.Event, chan struct{}) {
	if !s.lifecycle.deferredIdle || s.state == providersession.StateDisconnected ||
		s.lifecycle.startPending || s.lifecycle.active || s.lifecycle.pending != nil || s.lifecycle.idlePublishing != nil {
		return providersession.Event{}, nil
	}
	s.lifecycle.deferredIdle = false
	s.lifecycle.threadStatus = "idle"
	return s.reserveIdleLocked()
}

func (s *Supervisor) reserveIdleLocked() (providersession.Event, chan struct{}) {
	s.sequence++
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion,
		Sequence:        s.sequence,
		OccurredAt:      nowUTC(),
		Session:         s.session,
		Kind:            providersession.EventProgress,
		Correlation:     s.eventCorrelation("", ""),
		Summary:         "thread_idle",
	}
	done := make(chan struct{})
	s.lifecycle.idlePublishing = done
	return event, done
}

func (s *Supervisor) publishIdle(ctx context.Context, event providersession.Event, done chan struct{}) DisconnectReason {
	reason := s.publishOrderedContext(ctx, event, "event", "completed", auditLifecycle(s.State()), func() DisconnectReason {
		return s.persistIdleContext(ctx, event.Sequence)
	})
	s.mu.Lock()
	if s.lifecycle.idlePublishing == done {
		s.lifecycle.idlePublishing = nil
	}
	close(done)
	s.mu.Unlock()
	return reason
}

func itemClass(kind string) string {
	switch kind {
	case "userMessage":
		return "user"
	case "agentMessage":
		return "agent"
	case "reasoning":
		return "reasoning"
	case "plan":
		return "plan"
	case "commandExecution":
		return "command"
	case "fileChange":
		return "file"
	case "mcpToolCall":
		return "mcp"
	case reviewEnterItem, reviewExitItem:
		return "review"
	default:
		return "other"
	}
}

type earlyNotification struct {
	method string
	raw    json.RawMessage
}

func isEarlyTurnNotification(method string) bool {
	switch method {
	case terminalInteraction, "turn/started", "item/started", "item/updated", "item/completed", "item/commandExecution/outputDelta", "item/agentMessage/delta", "item/reasoning/textDelta",
		"item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded", "item/fileChange/patchUpdated", "thread/tokenUsage/updated",
		"item/plan/delta", "turn/plan/updated", "turn/diff/updated":
		return true
	default:
		return false
	}
}

func (s *Supervisor) receiveEarlyNotification(method string, raw json.RawMessage) (bool, DisconnectReason) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.lifecycle.startPending || s.lifecycle.turnID != "" {
		return false, ""
	}
	if !s.initialization.StableWire {
		return true, ""
	}
	if len(s.lifecycle.earlyNotifications) >= 32 || len(raw)+s.lifecycle.earlyNotificationBytes > 256*1024 {
		return false, DisconnectEventOrdering
	}
	s.lifecycle.earlyNotifications = append(s.lifecycle.earlyNotifications, earlyNotification{method: method, raw: raw})
	s.lifecycle.earlyNotificationBytes += len(raw)
	if wait := s.lifecycle.compactionWait; wait != nil && method == turnStartedNotification {
		close(wait.ready)
		s.mu.Unlock()
		<-wait.applied
		s.mu.Lock()
	}
	return true, ""
}

// flushEarlyNotifications validates bounded pre-acknowledgement frames against
// the exact accepted turn before releasing the protocol reader.
func (s *Supervisor) flushEarlyNotifications(ctx context.Context) DisconnectReason {
	s.mu.Lock()
	s.publishConfigurationNoticesLocked()
	s.publishMCPStartupLocked()
	pending := s.lifecycle.earlyNotifications
	s.lifecycle.earlyNotifications = nil
	s.lifecycle.earlyNotificationBytes = 0
	s.mu.Unlock()
	for _, notification := range pending {
		if reason := s.handleNotificationContext(ctx, notification.method, notification.raw); reason != "" {
			return reason
		}
	}
	return ""
}

func (s *Supervisor) discardEarlyUserMessage(method string, raw json.RawMessage) (DisconnectReason, bool) {
	var params struct {
		Item struct {
			Type string `json:"type"`
		} `json:"item"`
	}
	if json.Unmarshal(raw, &params) != nil {
		return DisconnectMalformedEnvelope, true
	}
	s.mu.RLock()
	pending := s.lifecycle.startPending && s.lifecycle.turnID == ""
	s.mu.RUnlock()
	if !pending || params.Item.Type != "userMessage" {
		return "", false
	}
	return "", true
}

func notificationClass(method string) string {
	switch method {
	case "thread/status/changed":
		return "thread_status"
	case "thread/started":
		return "thread_start"
	case "turn/started":
		return "turn_start"
	case "item/started":
		return "item_start"
	case "item/completed":
		return "item_complete"
	case "item/updated":
		return "item_update"
	case "item/agentMessage/delta":
		return "agent_delta"
	case "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded":
		return "reasoning_delta"
	case "item/plan/delta":
		return "plan_delta"
	case "thread/tokenUsage/updated":
		return "token_usage"
	case "turn/plan/updated":
		return "turn_plan"
	case "turn/diff/updated":
		return "turn_diff"
	case "model/safetyBuffering/updated", "model/verification":
		return "model_status"
	case "turn/completed":
		return "turn_complete"
	case "error":
		return "error"
	case autoReviewStarted, autoReviewCompleted:
		return "auto_review"
	case "warning":
		return "warning"
	case "deprecationNotice", guardianWarningNotification, windowsWarningNotification:
		return "environment_warning"
	case terminalInteraction:
		return "terminal_interaction"
	case "item/fileChange/patchUpdated":
		return "file_patch"
	case "process/exited", "process/outputDelta":
		return "process"
	case "skills/changed", "app/list/updated":
		return "configuration"
	case "thread/compacted", "thread/archived", "thread/closed", "thread/deleted", "thread/name/updated", "thread/unarchived":
		return "thread_lifecycle"
	case "thread/goal/cleared", "thread/goal/updated":
		return "thread_goal"
	case "turn/moderationMetadata":
		return "moderation"
	case "serverRequest/resolved":
		return "request_resolved"
	case "configWarning":
		return "config_warning"
	case "account/updated":
		return "account_update"
	case "account/rateLimits/updated":
		return "account_rate_limits"
	case "account/login/completed":
		return "account_login"
	case "mcpServer/oauthLogin/completed", "mcpServer/startupStatus/updated":
		return "mcp_status"
	case "hook/started", "hook/completed", "externalAgentConfig/import/completed", "externalAgentConfig/import/progress":
		return "integration"
	case "fs/changed", "fuzzyFileSearch/sessionCompleted", "fuzzyFileSearch/sessionUpdated":
		return "filesystem"
	case windowsSetupNotification:
		return "sandbox_status"
	default:
		return "other"
	}
}

func validItemShape(raw json.RawMessage) bool {
	var item struct {
		Type string `json:"type"`
	}
	if json.Unmarshal(raw, &item) != nil {
		return false
	}
	switch item.Type {
	case "userMessage":
		return nestedObjectFields(raw, "clientId", "content", "id", "type", "status")
	case "agentMessage":
		return nestedObjectFields(raw, "id", "memoryCitation", "phase", "text", "type", "status")
	case "reasoning":
		return nestedObjectFields(raw, "content", "id", "summary", "type", "status", "text")
	case "commandExecution":
		return nestedObjectFields(raw, "aggregatedOutput", "command", "commandActions", "cwd", "durationMs", "exitCode", "id", "processId", "source", "status", "type", "text")
	case "fileChange":
		return nestedObjectFields(raw, "changes", "id", "status", "type", "text")
	case "mcpToolCall":
		return nestedObjectFields(raw, "appContext", "arguments", "durationMs", "error", "id", "mcpAppResourceUri", "pluginId", "result", "server", "status", "tool", "type", "text")
	case "plan":
		return nestedObjectFields(raw, "id", "text", "type", "status")
	case "contextCompaction":
		return nestedObjectFields(raw, "id", "type")
	case reviewEnterItem, reviewExitItem:
		fields, ok := objectFields(raw, "id", "type", "review")
		var text *string
		return ok && json.Unmarshal(fields["review"], &text) == nil && text != nil && validAssistantText(*text)
	default:
		return false
	}
}

// notificationShapeAllowed is an intentionally narrow protocol boundary. It
// permits only the observed fields needed to classify an event (plus transient
// private content fields that are never projected or retained).
func notificationShapeAllowed(method string, raw json.RawMessage) bool {
	fields, ok := objectFields(raw, notificationFields(method)...)
	if !ok {
		return false
	}
	switch method {
	case "thread/started":
		return nestedObjectFields(fields["thread"], "id")
	case "item/started", "item/updated", "item/completed":
		return validItemShape(fields["item"])
	case "turn/started", "turn/completed":
		return nestedObjectFields(fields["turn"], "id", "status", "items", "itemsView", "startedAt", "completedAt", "durationMs", "error") && (len(fields["turn"]) == 0 || validTurnErrorShape(fields["turn"]))
	case "item/reasoning/textDelta", "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded":
		return validReasoningProgress(method, fields)
	case "thread/tokenUsage/updated":
		return validTokenUsageShape(fields["tokenUsage"])
	case "warning":
		return warningShapeAllowed(fields["warning"])
	case "error":
		return validErrorShape(fields["error"])
	case "serverRequest/resolved":
		return true
	default:
		return true
	}
}

func notificationFields(method string) []string {
	switch method {
	case "thread/started":
		return []string{"thread"}
	case "thread/status/changed":
		return []string{"threadId", "status"}
	case "turn/started", "turn/completed":
		return []string{"threadId", "turn"}
	case "item/started", "item/updated", "item/completed":
		return []string{"threadId", "turnId", "item", "startedAtMs", "completedAtMs"}
	case terminalInteraction:
		return []string{"threadId", "turnId", "itemId", "processId", "stdin"}
	case "item/agentMessage/delta", "item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/plan/delta":
		return []string{"threadId", "turnId", "itemId", "delta"}
	case "item/reasoning/textDelta":
		return []string{"threadId", "turnId", "itemId", "delta", "contentIndex"}
	case "item/reasoning/summaryTextDelta":
		return []string{"threadId", "turnId", "itemId", "delta", "summaryIndex"}
	case "item/mcpToolCall/progress":
		return []string{"threadId", "turnId", "itemId", "message"}
	case "item/fileChange/patchUpdated":
		return []string{"threadId", "turnId", "itemId", "changes"}
	case "item/reasoning/summaryPartAdded":
		return []string{"threadId", "turnId", "itemId", "summaryIndex"}
	case "thread/compacted":
		return []string{"threadId", "turnId"}
	case "turn/plan/updated":
		return []string{"threadId", "turnId", "explanation", "plan"}
	case "turn/diff/updated":
		return []string{"threadId", "turnId", "diff"}
	case "thread/tokenUsage/updated":
		return []string{"threadId", "turnId", "tokenUsage"}
	case "warning":
		return []string{"threadId", "turnId", "warning", "message"}
	case "error":
		return []string{"threadId", "turnId", "error", willRepeatField}
	case "serverRequest/resolved":
		return []string{"threadId", "requestId"}
	default:
		return nil
	}
}

func validTurnErrorShape(raw json.RawMessage) bool {
	var turn struct {
		Error json.RawMessage `json:"error"`
	}
	return json.Unmarshal(raw, &turn) == nil && (len(turn.Error) == 0 || string(turn.Error) == "null" || validErrorShape(turn.Error))
}

func validTokenUsageShape(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "totalTokens", "text", "last", "total", "modelContextWindow")
	if !ok {
		return false
	}
	if len(fields["totalTokens"]) != 0 {
		return validSafeCounter(fields["totalTokens"]) && len(fields["last"]) == 0 && len(fields["total"]) == 0 && len(fields["modelContextWindow"]) == 0
	}
	if len(fields["last"]) == 0 || len(fields["total"]) == 0 {
		return false
	}
	if modelWindow := fields["modelContextWindow"]; len(modelWindow) != 0 && !explicitJSONNull(modelWindow) && !validSafeCounter(modelWindow) {
		return false
	}
	return validTokenUsageBreakdown(fields["last"]) && validTokenUsageBreakdown(fields["total"])
}

func validTokenUsageBreakdown(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "cachedInputTokens", "inputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens")
	if !ok {
		return false
	}
	for _, name := range []string{"cachedInputTokens", "inputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens"} {
		if len(fields[name]) == 0 || !validSafeCounter(fields[name]) {
			return false
		}
	}
	return true
}

func validSafeCounter(raw json.RawMessage) bool {
	var value *uint64
	return json.Unmarshal(raw, &value) == nil && value != nil && *value <= maxSafeEventCounter
}

func tokenUsageTotal(usage tokenUsage) (uint64, bool) {
	if usage.TotalTokens != nil {
		return *usage.TotalTokens, true
	}
	if usage.Total.TotalTokens == nil {
		return 0, false
	}
	return *usage.Total.TotalTokens, true
}

func validErrorShape(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "codexErrorInfo", "message", "stack", "additionalDetails")
	if !ok || len(fields["message"]) == 0 {
		return false
	}
	var message string
	if json.Unmarshal(fields["message"], &message) != nil || len(message) > 4096 {
		return false
	}
	if len(fields["codexErrorInfo"]) == 0 || string(fields["codexErrorInfo"]) == "null" {
		return true
	}
	return len(fields["codexErrorInfo"]) <= 4096 && json.Valid(fields["codexErrorInfo"])
}

func (s *Supervisor) eventCorrelation(turnID, itemID string) providersession.Correlation {
	return providersession.Correlation{ProcessIncarnationID: s.processRef, ConnectionID: s.connectionRef, SessionID: s.session.SessionID, InteractionID: turnID, ActivityID: itemID}
}

func (s *Supervisor) lifecycleCorrelation(turnID, itemID string) providersession.Correlation {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.eventCorrelation(turnID, itemID)
}

func (s *Supervisor) validActiveTurn(params eventParams) bool {
	return s.lifecycle.active && validID(params.ThreadID) && validID(params.TurnID) && params.ThreadID == s.lifecycle.threadID && params.TurnID == s.lifecycle.turnID
}

func (s *Supervisor) validTurnNotification(params eventParams) bool {
	return s.lifecycle.active && (params.ThreadID == "" || validID(params.ThreadID) && params.ThreadID == s.lifecycle.threadID) && validID(params.Turn.ID) && params.Turn.ID == s.lifecycle.turnID
}

func (s *Supervisor) validActiveItem(params eventParams) bool {
	return s.validActiveTurn(params) && s.lifecycle.itemID != "" && params.Item.ID == s.lifecycle.itemID
}

func validReasoningProgress(method string, fields map[string]json.RawMessage) bool {
	indexField := "summaryIndex"
	if method == "item/reasoning/textDelta" {
		indexField = "contentIndex"
	}
	var index *int64
	if json.Unmarshal(fields[indexField], &index) != nil || index == nil || *index < 0 {
		return false
	}
	// eventParams decodes the string. Distinguish an empty chunk from null
	// or a missing field without decoding a second copy of the text.
	delta := fields["delta"]
	return method == "item/reasoning/summaryPartAdded" || (len(delta) > 0 && delta[0] == '"')
}

func (s *Supervisor) validDelta(params eventParams) bool {
	return s.validActiveTurn(params) && s.lifecycle.itemID != "" && validID(params.ItemID) && params.ItemID == s.lifecycle.itemID
}

func eventMismatch(correlation bool) DisconnectReason {
	if correlation {
		return DisconnectCorrelationMismatch
	}
	return DisconnectEventOrdering
}

func validID(value string) bool { return identifierPattern.MatchString(value) }

func validThreadStatus(status string) bool {
	switch status {
	case "active", "idle", "notLoaded", "systemError":
		return true
	default:
		return false
	}
}

func validThreadTransition(from, to string) bool {
	switch from {
	case "notLoaded", "idle":
		return to == "active"
	case "active":
		return to == "idle" || to == "notLoaded" || to == "systemError"
	case "systemError":
		return to == "idle" || to == "notLoaded"
	default:
		return false
	}
}

func threadStatusSummary(status string) string {
	switch status {
	case "notLoaded":
		return "thread_not_loaded"
	case "systemError":
		return "thread_system_error"
	default:
		return "thread_" + status
	}
}

func threadStatus(raw json.RawMessage) string {
	var value string
	if json.Unmarshal(raw, &value) == nil {
		return value
	}
	fields, ok := objectFields(raw, "type", "activeFlags")
	if !ok || json.Unmarshal(fields["type"], &value) != nil {
		return ""
	}
	return value
}

func threadStatusShape(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return "string_other"
	}
	fields, ok := objectFields(raw, "type", "activeFlags")
	if !ok {
		return "object_extended"
	}
	if json.Unmarshal(fields["type"], &text) != nil || text == "" {
		return "object_invalid_type"
	}
	return "object_other"
}

func turnEventStatus(raw json.RawMessage) string {
	var value string
	if json.Unmarshal(raw, &value) == nil {
		return value
	}
	fields, ok := objectFields(raw, "type", "activeFlags")
	if !ok || json.Unmarshal(fields["type"], &value) != nil {
		return ""
	}
	return value
}

func validTurnTerminal(status string) bool {
	return status == "completed" || status == "interrupted" || status == "failed"
}

func validItemStarted(kind, status string) bool {
	if status == "inProgress" {
		return true
	}
	if kind == "userMessage" && status == "completed" {
		return true
	}
	return status == "" && itemAllowsNoStatus(kind)
}

func validItemCompleted(kind, status string, stableWire bool) bool {
	// A declined tool is a terminal item, not a decision about the enclosing turn.
	if status == "declined" {
		return stableWire && (kind == "commandExecution" || kind == "fileChange")
	}

	if status == "completed" || status == "failed" {
		return true
	}
	return status == "" && itemAllowsNoStatus(kind)
}

func itemAllowsNoStatus(kind string) bool {
	switch kind {
	case "userMessage", "agentMessage", "reasoning", "plan", "contextCompaction", reviewEnterItem, reviewExitItem:
		return true
	default:
		return false
	}
}

func validItemType(kind string) bool {
	switch kind {
	case "userMessage", "agentMessage", "reasoning", "commandExecution", "fileChange", "mcpToolCall", "plan", "contextCompaction",
		reviewEnterItem, reviewExitItem:
		return true
	default:
		return false
	}
}

func validAssistantText(text string) bool {
	return len(text) <= maxCompletedTurnTextBytes && utf8.ValidString(text) && !strings.ContainsRune(text, '\x00')
}

func safeTokenSummary(total uint64) string {
	return "token_usage_total_" + strconv.FormatUint(total, 10)
}

func providerErrorWillRepeat(raw json.RawMessage) (bool, bool) {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil {
		return false, false
	}
	value, present := fields[willRepeatField]
	if !present {
		return false, true
	}
	var repeating *bool
	if json.Unmarshal(value, &repeating) != nil || repeating == nil {
		return false, false
	}
	return *repeating, true
}

func classifyEventError(raw json.RawMessage) string {
	var wrapped struct {
		CodexErrorInfo json.RawMessage `json:"codexErrorInfo"`
	}
	if len(raw) == 0 || json.Unmarshal(raw, &wrapped) != nil {
		return "unknown"
	}
	if len(wrapped.CodexErrorInfo) == 0 || string(wrapped.CodexErrorInfo) == "null" {
		return "other"
	}
	classification := classifyErrorInfo(wrapped.CodexErrorInfo)
	if classification == "unknown" {
		return "other"
	}
	return classification
}

func classifyErrorInfo(raw json.RawMessage) string {
	var kind string
	if json.Unmarshal(raw, &kind) == nil {
		switch kind {
		case "contextWindowExceeded":
			return "context_window_exceeded"
		case "sessionBudgetExceeded":
			return "session_budget_exceeded"
		case "usageLimitExceeded":
			return "usage_limit_exceeded"
		case "serverOverloaded":
			return "server_overloaded"
		case "cyberPolicy":
			return "cyber_policy"
		case "internalServerError":
			return "internal_server_error"
		case "unauthorized":
			return "unauthorized"
		case "badRequest":
			return "bad_request"
		case "threadRollbackFailed":
			return "thread_rollback_failed"
		case "sandboxError":
			return "sandbox_error"
		case "other":
			return "other"
		default:
			return "unknown"
		}
	}
	var detail map[string]json.RawMessage
	if json.Unmarshal(raw, &detail) != nil {
		return "unknown"
	}
	for wire, safe := range map[string]string{"httpConnectionFailed": "http_connection_failed", "responseStreamConnectionFailed": "response_stream_connection_failed", "responseStreamDisconnected": "response_stream_disconnected", "responseTooManyFailedAttempts": "response_too_many_failed_attempts", "activeTurnNotSteerable": "active_turn_not_steerable"} {
		if _, found := detail[wire]; found {
			return safe
		}
	}
	return "unknown"
}

func nowUTC() time.Time { return time.Now().UTC() }
