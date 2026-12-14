package appserversupervisor

import (
	"crypto/sha256"
	"encoding/json"
	"strconv"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	autoReviewStarted     = "item/autoApprovalReview/started"
	autoReviewCompleted   = "item/autoApprovalReview/completed"
	maxAutoReviewsPerTurn = 128
)

// Auto-reviews are provider reports, never requests for a local decision.
// One item may have several reviews. Network reviews may have no target item.
type autoReviewState struct {
	number  int
	started int64
	target  string
	action  [sha256.Size]byte
	outcome string
}

type autoReviewNotice struct {
	ThreadID       string          `json:"threadId"`
	TurnID         string          `json:"turnId"`
	ReviewID       string          `json:"reviewId"`
	TargetItemID   *string         `json:"targetItemId"`
	StartedAt      *int64          `json:"startedAtMs"`
	CompletedAt    *int64          `json:"completedAtMs"`
	DecisionSource string          `json:"decisionSource"`
	Action         json.RawMessage `json:"action"`
	Review         json.RawMessage `json:"review"`
}

// Only the discriminator is displayed. Hash the action with sorted top-level
// keys so an interleaved completion cannot swap the reviewed action.
func autoReviewAction(raw json.RawMessage) (string, [sha256.Size]byte) {
	var empty [sha256.Size]byte
	var fields map[string]json.RawMessage
	if !uniqueJSONObjectKeys(raw, "type") || json.Unmarshal(raw, &fields) != nil {
		return "", empty
	}
	var kind string
	if json.Unmarshal(fields["type"], &kind) != nil {
		return "", empty
	}
	var label string
	var required []string
	switch kind {
	case "command":
		label = "Command"
		required = []string{"command", "source", "cwd"}
	case "execve":
		label = "Program execution"
		required = []string{"argv", "program", "source", "cwd"}
	case "applyPatch":
		label = "File changes"
		required = []string{"cwd", "files"}
	case "networkAccess":
		label = "Network access"
		required = []string{"host", "port", "target", "protocol"}
	case "mcpToolCall":
		label = "MCP tool"
		required = []string{"server", "toolName"}
	case "requestPermissions":
		label = "Permission request"
		required = []string{"permissions"}
	default:
		return "", empty
	}
	for _, key := range required {
		if len(fields[key]) == 0 || string(fields[key]) == "null" {
			return "", empty
		}
	}
	encoded, err := json.Marshal(fields)
	if err != nil {
		return "", empty
	}
	return label, sha256.Sum256(encoded)
}

func (notice autoReviewNotice) outcome(method string) string {
	var review struct {
		Status string `json:"status"`
	}
	if !uniqueJSONObjectKeys(notice.Review, "status") || json.Unmarshal(notice.Review, &review) != nil {
		return ""
	}
	if method == autoReviewStarted {
		if review.Status != "inProgress" || notice.CompletedAt != nil || notice.DecisionSource != "" {
			return ""
		}
		return "In progress"
	}
	if notice.CompletedAt == nil || notice.DecisionSource != "agent" {
		return ""
	}
	switch review.Status {
	case "approved":
		return "Approved"
	case "denied":
		return "Denied"
	case "timedOut":
		return "Timed out"
	case "aborted":
		return "Aborted"
	default:
		return ""
	}
}

func (s *Supervisor) handleAutoReview(method string, raw json.RawMessage) DisconnectReason {
	var notice autoReviewNotice
	if !uniqueJSONObjectKeys(raw, "threadId", "turnId", "reviewId", "targetItemId",
		"startedAtMs", "completedAtMs", "decisionSource", "action", "review") ||
		json.Unmarshal(raw, &notice) != nil || notice.StartedAt == nil ||
		!validID(notice.ThreadID) || !validID(notice.TurnID) || !validID(notice.ReviewID) {
		return DisconnectMalformedEnvelope
	}
	action, digest := autoReviewAction(notice.Action)
	status := notice.outcome(method)
	if action == "" || status == "" {
		return DisconnectUnsupportedSchema
	}
	state := autoReviewState{started: *notice.StartedAt, action: digest}
	if notice.TargetItemID != nil {
		if !validID(*notice.TargetItemID) {
			return DisconnectMalformedEnvelope
		}
		state.target = *notice.TargetItemID
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || !s.lifecycle.active || s.state == providersession.StateDisconnected {
		return DisconnectLifecycleRejected
	}
	if notice.ThreadID != s.lifecycle.threadID || notice.TurnID != s.lifecycle.turnID {
		return DisconnectCorrelationMismatch
	}
	reviews := s.lifecycle.autoReviews
	if reviews == nil {
		reviews = make(map[string]autoReviewState)
		s.lifecycle.autoReviews = reviews
	}
	if prior, found := reviews[notice.ReviewID]; found {
		if prior.started != state.started || prior.target != state.target || prior.action != state.action {
			return DisconnectCorrelationMismatch
		}
		if prior.outcome == status {
			return ""
		}
		if prior.outcome != "In progress" {
			return DisconnectEventOrdering
		}
		state.number = prior.number
	} else {
		// A terminal notification can arrive without an earlier progress frame.
		if len(reviews) >= maxAutoReviewsPerTurn {
			return DisconnectEventOrdering
		}
		state.number = len(reviews) + 1
	}
	state.outcome = status
	reviews[notice.ReviewID] = state
	label := "Codex auto-review " + strconv.Itoa(state.number) + " · " + action + " · " + status
	return s.publishTransientUpdateLocked(TransientActivity{Tool: label})
}
