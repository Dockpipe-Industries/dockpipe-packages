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

// Account notices have no turn ID. A plan update or a login result cannot
// establish that the original account still owns this session. Preserve the
// disconnect and only explain it for a validated notice during an active turn.
func (s *Supervisor) accountNoticeReason(method string, raw json.RawMessage) DisconnectReason {
	switch method {
	case "account/login/completed":
		fields, ok := objectFields(raw, "success", "loginId", "error")
		var success *bool
		var loginID, detail *string
		if !ok || json.Unmarshal(fields["success"], &success) != nil || success == nil {
			return DisconnectMalformedEnvelope
		}
		if value, present := fields["loginId"]; present && json.Unmarshal(value, &loginID) != nil {
			return DisconnectMalformedEnvelope
		}
		if value, present := fields["error"]; present && json.Unmarshal(value, &detail) != nil {
			return DisconnectMalformedEnvelope
		}
	case "account/updated":
		var notice struct {
			AuthMode *string `json:"authMode"`
			PlanType *string `json:"planType"`
		}
		if _, ok := objectFields(raw, "authMode", "planType"); !ok || json.Unmarshal(raw, &notice) != nil {
			return DisconnectMalformedEnvelope
		}
		if notice.AuthMode != nil {
			switch *notice.AuthMode {
			case "apikey", "chatgpt", "chatgptAuthTokens", "headers", "agentIdentity", "personalAccessToken", "bedrockApiKey":
			default:
				return DisconnectUnsupportedSchema
			}
		}
		if notice.PlanType != nil && *notice.PlanType != "unknown" && inspectionPlanName(*notice.PlanType) == "" {
			return DisconnectUnsupportedSchema
		}
	default:
		return DisconnectUnsupportedEvent
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.started || !s.initialized || !s.lifecycle.active || s.state == providersession.StateDisconnected {
		return DisconnectLifecycleRejected
	}
	return DisconnectAccountNotice
}

func validateConfigurationNotice(method string, raw json.RawMessage) DisconnectReason {
	if method == windowsWarningNotification {
		var warning struct {
			ExtraCount  *uint64   `json:"extraCount"`
			FailedScan  *bool     `json:"failedScan"`
			SamplePaths []*string `json:"samplePaths"`
		}
		if _, ok := objectFields(raw, "extraCount", "failedScan", "samplePaths"); !ok ||
			json.Unmarshal(raw, &warning) != nil || warning.ExtraCount == nil ||
			warning.FailedScan == nil || warning.SamplePaths == nil {
			return DisconnectMalformedEnvelope
		}
		for _, path := range warning.SamplePaths {
			if path == nil {
				return DisconnectMalformedEnvelope
			}
		}
		return ""
	}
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

func (s *Supervisor) handleWindowsSetupNotice(raw json.RawMessage) DisconnectReason {
	var notice struct {
		Mode    *string `json:"mode"`
		Success *bool   `json:"success"`
		Error   *string `json:"error"`
	}
	if _, ok := objectFields(raw, "mode", "success", "error"); !ok ||
		json.Unmarshal(raw, &notice) != nil || notice.Mode == nil || notice.Success == nil {
		return DisconnectMalformedEnvelope
	}
	if *notice.Mode != "elevated" && *notice.Mode != "unelevated" {
		return DisconnectUnsupportedSchema
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	result, previous := &s.windowsSetupFailure, &s.windowsSetupSuccess
	if *notice.Success {
		result, previous = previous, result
	}
	// Before the first turn, retain only the latest result. A provider
	// report never establishes readiness or changes the session policy.
	if *previous == noticePending {
		*previous = noticeUnseen
	}
	if *result == noticeUnseen {
		*result = noticePending
		s.publishConfigurationNoticesLocked()
	}
	return ""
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
	case windowsWarningNotification:
		state = &s.windowsWarning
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

// Remote status belongs to the server process. Keep only fixed display labels,
// never the native host, installation or environment identity.
type remoteStatusNotice struct {
	current string
	shown   string
	count   int
}

func (s *Supervisor) handleRemoteStatus(raw json.RawMessage) DisconnectReason {
	var notice struct {
		Status         *string `json:"status"`
		ServerName     *string `json:"serverName"`
		InstallationID *string `json:"installationId"`
		EnvironmentID  *string `json:"environmentId"`
	}
	if _, ok := objectFields(raw, "status", "serverName", "installationId", "environmentId"); !ok ||
		json.Unmarshal(raw, &notice) != nil || notice.Status == nil ||
		notice.ServerName == nil || notice.InstallationID == nil {
		return DisconnectMalformedEnvelope
	}
	var label string
	switch *notice.Status {
	case "disabled":
		label = "Disabled"
	case "connecting":
		label = "Connecting"
	case "connected":
		label = "Connected"
	case "errored":
		label = "Connection error"
	default:
		return DisconnectUnsupportedSchema
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.remoteStatus.current = label
	s.publishRemoteStatusLocked()
	return ""
}

func (s *Supervisor) publishRemoteStatusLocked() {
	status := &s.remoteStatus
	if !s.lifecycle.active || s.state == providersession.StateDisconnected || s.activitySink == nil ||
		status.current == "" || status.current == status.shown {
		return
	}
	// Avoid adding a disabled banner to every local chat.
	if status.current == "Disabled" && status.shown == "" {
		return
	}
	const limit = 8
	if status.count > limit {
		return
	}
	status.shown = status.current
	status.count++
	message := "Codex remote control · " + status.shown
	if status.count > limit {
		message = "Codex remote control · Further status changes hidden"
	}
	s.publishTransientUpdateLocked(TransientActivity{Tool: message})
}

func (s *Supervisor) publishConfigurationNoticesLocked() {
	s.publishRemoteStatusLocked()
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
	if s.windowsSetupSuccess == noticePending {
		s.windowsSetupSuccess = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex reported Windows sandbox setup succeeded · Check readiness"})
	}
	if s.windowsSetupFailure == noticePending {
		s.windowsSetupFailure = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex reported Windows sandbox setup failed · Check readiness"})
	}
	if s.windowsWarning == noticePending {
		s.windowsWarning = noticePublished
		s.publishTransientUpdateLocked(TransientActivity{Tool: "Codex Windows warning · Check write permissions"})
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
