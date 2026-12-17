package appserversupervisor

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

// Only ordinary warnings can omit the thread target. Neither kind has a turn ID.
// Never use them to advance the lifecycle or attest to a provider outcome.
func (s *Supervisor) handleProviderWarning(method string, raw json.RawMessage) DisconnectReason {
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
	if method == guardianWarningNotification && warning.ThreadID == nil {
		return DisconnectMalformedEnvelope
	}
	if warning.ThreadID != nil {
		if !validID(*warning.ThreadID) {
			return DisconnectMalformedEnvelope
		}
		if !s.initialization.ToolProgress {
			return ""
		}
		// A detached review receives its child thread ID at acknowledgement.
		// Hold only the routing information until the target is known.
		warning.Message = new(string)
		target, err := json.Marshal(warning)
		if err != nil {
			return DisconnectMalformedEnvelope
		}
		if buffered, reason := s.receiveEarlyNotification(method, target); buffered || reason != "" {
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
		*warning.ThreadID != s.lifecycle.threadID {
		return ""
	}
	if method == guardianWarningNotification {
		if s.guardianWarningShown {
			return ""
		}
		s.guardianWarningShown = true
		return s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex Guardian warning · Details kept private"})
	}
	if s.threadWarningShown {
		return ""
	}
	s.threadWarningShown = true
	return s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex thread warning · Details kept private"})
}

// These notifications describe provider UI state only. Never use their model
// names or verification labels to update the selected model or access policy.
func (s *Supervisor) handleModelNotice(method string, raw json.RawMessage) DisconnectReason {
	var notice struct {
		ThreadID      string    `json:"threadId"`
		TurnID        string    `json:"turnId"`
		Model         string    `json:"model"`
		FasterModel   *string   `json:"fasterModel"`
		Reasons       []*string `json:"reasons"`
		UseCases      []*string `json:"useCases"`
		ShowBuffering *bool     `json:"showBufferingUi"`
		Verifications []string  `json:"verifications"`
	}
	if json.Unmarshal(raw, &notice) != nil || !validID(notice.ThreadID) || !validID(notice.TurnID) {
		return DisconnectMalformedEnvelope
	}
	switch method {
	case "model/safetyBuffering/updated":
		if _, ok := objectFields(raw, "threadId", "turnId", "model", "fasterModel", "reasons", "useCases", "showBufferingUi"); !ok ||
			notice.ShowBuffering == nil || notice.Model == "" || notice.Reasons == nil || notice.UseCases == nil {
			return DisconnectMalformedEnvelope
		}
		for _, values := range [][]*string{notice.Reasons, notice.UseCases} {
			for _, value := range values {
				if value == nil {
					return DisconnectMalformedEnvelope
				}
			}
		}
	case "model/verification":
		if _, ok := objectFields(raw, "threadId", "turnId", "verifications"); !ok || notice.Verifications == nil {
			return DisconnectMalformedEnvelope
		}
		for _, value := range notice.Verifications {
			if value != "trustedAccessForCyber" {
				return DisconnectUnsupportedSchema
			}
		}
	default:
		return DisconnectUnsupportedEvent
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || !s.lifecycle.active || s.state == providersession.StateDisconnected {
		return DisconnectLifecycleRejected
	}
	if notice.ThreadID != s.lifecycle.threadID || notice.TurnID != s.lifecycle.turnID {
		return DisconnectCorrelationMismatch
	}
	if method == "model/verification" {
		if len(notice.Verifications) == 0 || s.lifecycle.modelVerificationShown {
			return ""
		}
		s.lifecycle.modelVerificationShown = true
		return s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex model verification notice"})
	}
	if s.lifecycle.modelBuffering == *notice.ShowBuffering {
		return ""
	}
	s.lifecycle.modelBuffering = *notice.ShowBuffering
	label := "Codex buffering indicator cleared"
	if s.lifecycle.modelBuffering {
		label = "Codex is buffering the response"
	}
	return s.publishTransientUpdateLocked(TransientActivity{Tool: label})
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
