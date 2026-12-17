package appserversupervisor

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

func hookEventLabel(event string) string {
	switch event {
	case "preToolUse":
		return "Before tool use"
	case "permissionRequest":
		return "Permission request"
	case "postToolUse":
		return "After tool use"
	case "preCompact":
		return "Before compaction"
	case "postCompact":
		return "After compaction"
	case "sessionStart":
		return "Session start"
	case "userPromptSubmit":
		return "Prompt submission"
	case "subagentStart":
		return "Subagent start"
	case "subagentStop":
		return "Subagent stop"
	case "stop":
		return "Stop"
	default:
		return ""
	}
}

// Hook output, source paths and run IDs stay out of the activity stream.
// A hook outcome never changes the active item or confirms the turn.
func (s *Supervisor) handleHookNotification(method string, raw json.RawMessage) DisconnectReason {
	var notice struct {
		ThreadID string          `json:"threadId"`
		TurnID   *string         `json:"turnId"`
		Run      json.RawMessage `json:"run"`
	}
	if !uniqueJSONObjectKeys(raw, "threadId", "turnId", "run") ||
		json.Unmarshal(raw, &notice) != nil || !validID(notice.ThreadID) ||
		(notice.TurnID != nil && !validID(*notice.TurnID)) {
		return DisconnectMalformedEnvelope
	}

	var run struct {
		Event  string `json:"eventName"`
		Status string `json:"status"`
		Mode   string `json:"executionMode"`
		Scope  string `json:"scope"`
	}
	if !uniqueJSONObjectKeys(notice.Run, "eventName", "status", "scope", "executionMode") ||
		json.Unmarshal(notice.Run, &run) != nil || (run.Scope != "thread" && run.Scope != "turn") ||
		(run.Mode != "async" && run.Mode != "sync") {
		return DisconnectMalformedEnvelope
	}
	event := hookEventLabel(run.Event)
	status := map[string]string{
		"running": "Running", "completed": "Completed", "blocked": "Blocked",
		"failed": "Failed", "stopped": "Stopped",
	}[run.Status]
	if event == "" || status == "" || (method == "hook/started") != (run.Status == "running") {
		return DisconnectMalformedEnvelope
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || s.state == providersession.StateDisconnected {
		return DisconnectLifecycleRejected
	}
	if s.lifecycle.threadID != "" && notice.ThreadID != s.lifecycle.threadID {
		return DisconnectCorrelationMismatch
	}
	if run.Scope != "turn" || notice.TurnID == nil || !s.lifecycle.active {
		return ""
	}
	if s.lifecycle.threadID == "" || *notice.TurnID != s.lifecycle.turnID {
		// An asynchronous hook can finish after a later turn has begun.
		if method == "hook/completed" && run.Mode == "async" && s.lifecycle.threadID != "" {
			return ""
		}
		return DisconnectCorrelationMismatch
	}
	return s.publishTransientUpdateLocked(TransientActivity{Tool: "Hook · " + event + " · " + status})
}
