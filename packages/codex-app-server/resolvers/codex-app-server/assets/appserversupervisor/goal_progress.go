package appserversupervisor

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

// Goal notices describe the thread. They never confirm a turn, change its
// lifecycle, or contribute to the provider's token accounting.
func (s *Supervisor) handleGoalNotification(method string, raw json.RawMessage) DisconnectReason {
	cleared := method == "thread/goal/cleared"
	allowed := []string{"threadId"}
	if !cleared {
		allowed = append(allowed, "turnId", "goal")
	}
	fields, ok := objectFields(raw, allowed...)
	var threadID, turnID string
	if !ok || json.Unmarshal(fields["threadId"], &threadID) != nil || !validID(threadID) {
		return DisconnectMalformedEnvelope
	}
	status := "Cleared"
	if !cleared {
		if value, present := fields["turnId"]; present && string(value) != "null" {
			if json.Unmarshal(value, &turnID) != nil || !validID(turnID) {
				return DisconnectMalformedEnvelope
			}
		}
		goal, err := parseThreadGoal(fields["goal"], threadID)
		if err != nil {
			return DisconnectMalformedEnvelope
		}
		status = goal.Status
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || s.state == providersession.StateDisconnected || s.lifecycle.threadID == "" {
		return DisconnectLifecycleRejected
	}
	if threadID != s.lifecycle.threadID {
		return DisconnectCorrelationMismatch
	}
	if !s.initialization.GoalProgress || !s.lifecycle.active {
		return ""
	}
	if turnID != "" && turnID != s.lifecycle.turnID {
		return DisconnectCorrelationMismatch
	}

	// Resume can report a clear even when goals are disabled. Only show a
	// clear after a goal was observed in the same active turn.
	if s.lifecycle.goalProgressTurn != s.lifecycle.turnID {
		s.lifecycle.goalProgressTurn = s.lifecycle.turnID
		s.lifecycle.goalProgressStatus = ""
	}
	if status == s.lifecycle.goalProgressStatus || cleared && s.lifecycle.goalProgressStatus == "" {
		return ""
	}
	s.lifecycle.goalProgressStatus = status
	return s.publishTransientUpdateLocked(TransientActivity{Tool: "Provider goal · " + status})
}
