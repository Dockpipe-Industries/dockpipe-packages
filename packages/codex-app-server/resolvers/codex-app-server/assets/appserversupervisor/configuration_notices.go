package appserversupervisor

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

// These notices belong to the server process. Keep only their presence until
// the first accepted turn so a startup warning cannot precede the thread frame.
type noticeState uint8

const (
	noticeUnseen noticeState = iota
	noticePending
	noticePublished
)

func validateConfigurationNotice(method string, raw json.RawMessage) DisconnectReason {
	if method == skillsChangedNotification {
		if _, ok := objectFields(raw); !ok {
			return DisconnectMalformedEnvelope
		}
		return ""
	}
	allowed := []string{"summary", "details"}
	if method == "configWarning" {
		allowed = append(allowed, "path", "range")
	}
	fields, ok := objectFields(raw, allowed...)
	if !ok {
		return DisconnectMalformedEnvelope
	}
	var notice struct {
		Summary *string `json:"summary"`
		Details *string `json:"details"`
		Path    *string `json:"path"`
	}
	if json.Unmarshal(raw, &notice) != nil || notice.Summary == nil {
		return DisconnectMalformedEnvelope
	}
	location := fields["range"]
	if len(location) != 0 && string(location) != "null" {
		positions, ok := objectFields(location, "start", "end")
		if !ok || !validNoticePosition(positions["start"]) || !validNoticePosition(positions["end"]) {
			return DisconnectMalformedEnvelope
		}
	}
	return ""
}

func validNoticePosition(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "line", "column")
	if !ok {
		return false
	}
	var line, column *uint64
	return json.Unmarshal(fields["line"], &line) == nil && line != nil &&
		json.Unmarshal(fields["column"], &column) == nil && column != nil
}

func (s *Supervisor) handleConfigurationNotice(method string, raw json.RawMessage) DisconnectReason {
	if reason := validateConfigurationNotice(method, raw); reason != "" {
		return reason
	}
	if !s.initialization.ToolProgress {
		return ""
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	state := &s.configurationWarning
	switch method {
	case "deprecationNotice":
		state = &s.deprecationNotice
	case skillsChangedNotification:
		state = &s.skillsChanged
	}
	if *state == noticeUnseen {
		*state = noticePending
		s.publishConfigurationNoticesLocked()
	}
	return ""
}

func (s *Supervisor) publishConfigurationNoticesLocked() {
	if !s.lifecycle.active || s.state == providersession.StateDisconnected || s.activitySink == nil {
		return
	}
	if s.skillsChanged == noticePending {
		s.skillsChanged = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Skills changed · Reopen Skills to refresh"})
	}
	if s.sessionWarning == noticePending {
		s.sessionWarning = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex session warning · Details kept private"})
	}
	if s.configurationWarning == noticePending {
		s.configurationWarning = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex configuration warning · Check local settings"})
	}
	if s.deprecationNotice == noticePending {
		s.deprecationNotice = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex deprecation notice · Check local settings"})
	}
}
