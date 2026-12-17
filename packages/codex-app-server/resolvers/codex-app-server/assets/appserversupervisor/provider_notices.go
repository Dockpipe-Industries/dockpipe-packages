package appserversupervisor

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

// Stable warnings have an optional thread target and no turn identity.
// Never use them to advance the lifecycle or attest to a provider outcome.
func (s *Supervisor) handleProviderWarning(raw json.RawMessage) DisconnectReason {
	if _, ok := objectFields(raw, "threadId", "message"); !ok {
		return DisconnectMalformedEnvelope
	}
	var warning struct {
		ThreadID *string `json:"threadId"`
		Message  *string `json:"message"`
	}
	if json.Unmarshal(raw, &warning) != nil || warning.Message == nil {
		return DisconnectMalformedEnvelope
	}
	if warning.ThreadID != nil {
		if !validID(*warning.ThreadID) {
			return DisconnectMalformedEnvelope
		}
		// A detached review receives its child thread ID at acknowledgement.
		// Hold only the routing information until the target is known.
		warning.Message = new(string)
		target, err := json.Marshal(warning)
		if err != nil {
			return DisconnectMalformedEnvelope
		}
		if buffered, reason := s.receiveEarlyNotification(globalWarningNotification, target); buffered || reason != "" {
			return reason
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if warning.ThreadID == nil {
		if s.sessionWarning == noticeUnseen {
			s.sessionWarning = noticePending
			s.publishConfigurationNoticesLocked()
		}
		return ""
	}
	if !s.lifecycle.active || s.state == providersession.StateDisconnected ||
		*warning.ThreadID != s.lifecycle.threadID || s.threadWarningShown {
		return ""
	}
	s.threadWarningShown = true
	return s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex thread warning · Details kept private"})
}

// The stable stream can report a 401 under a transport error, then finish
// with "other". Use only the structured status for the transient notice.
// Keep the original category in the lifecycle and audit records.
func providerHTTPUnauthorized(raw json.RawMessage) bool {
	var wrapped struct {
		Info json.RawMessage `json:"codexErrorInfo"`
	}
	if json.Unmarshal(raw, &wrapped) != nil {
		return false
	}
	kinds, ok := objectFields(wrapped.Info, "httpConnectionFailed", "responseStreamConnectionFailed",
		"responseStreamDisconnected", "responseTooManyFailedAttempts")
	if !ok || len(kinds) != 1 {
		return false
	}
	for _, detail := range kinds {
		fields, valid := objectFields(detail, "httpStatusCode")
		return valid && string(fields["httpStatusCode"]) == "401"
	}
	return false
}

func providerErrorLabel(classification string, repeating bool, raw json.RawMessage) string {
	if providerHTTPUnauthorized(raw) {
		classification = "unauthorized"
	}
	label := "Codex reported an error"
	switch classification {
	case "context_window_exceeded":
		label = "Context window exceeded"
	case "session_budget_exceeded":
		label = "Session budget exceeded"
	case "usage_limit_exceeded":
		label = "Usage limit reached"
	case "server_overloaded":
		label = "Server overloaded"
	case "internal_server_error":
		label = "Internal server error"
	case "unauthorized":
		label = "Authorization failed · Check codex login status"
	case "bad_request":
		label = "Request rejected"
	case "sandbox_error":
		label = "Sandbox error"
	case "http_connection_failed", "response_stream_connection_failed":
		label = "Connection failed"
	case "response_stream_disconnected":
		label = "Response stream disconnected"
	case "response_too_many_failed_attempts":
		label = "Too many failed attempts"
	case "active_turn_not_steerable":
		label = "Active turn cannot be steered"
	}
	if repeating {
		return label + " · Codex will retry"
	}
	return label
}
