package appserversupervisor

import (
	"crypto/sha256"
	"encoding/json"
	"strconv"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	maxStartupServers = 64
	maxStartupLabels  = 16
)

type mcpStartupKey struct {
	thread string
	server [sha256.Size]byte
}

// Startup can precede the thread/start response. Wait for the accepted turn
// before projecting any counts and never retain server names or diagnostics.
type mcpStartupProgress struct {
	status    map[mcpStartupKey]string
	lastLabel string
	labels    int
	overflow  bool
}

func (s *Supervisor) handleMCPStartup(raw json.RawMessage) DisconnectReason {
	if _, ok := objectFields(raw, "threadId", "name", "status", "error", "failureReason"); !ok {
		return DisconnectMalformedEnvelope
	}
	var notice struct {
		Thread *string `json:"threadId"`
		Name   string  `json:"name"`
		Status string  `json:"status"`
		Error  *string `json:"error"`
		Reason *string `json:"failureReason"`
	}
	if json.Unmarshal(raw, &notice) != nil || notice.Name == "" {
		return DisconnectMalformedEnvelope
	}
	switch notice.Status {
	case "starting", "ready", "failed", "cancelled":
	default:
		return DisconnectMalformedEnvelope
	}
	if notice.Reason != nil {
		if notice.Status != "failed" || *notice.Reason != "reauthenticationRequired" {
			return DisconnectMalformedEnvelope
		}
		notice.Status = "awaiting sign-in"
	}
	if notice.Thread == nil {
		return ""
	}
	if !validID(*notice.Thread) {
		return DisconnectMalformedEnvelope
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.state == providersession.StateDisconnected || s.activitySink == nil ||
		(s.lifecycle.active && *notice.Thread != s.lifecycle.threadID) {
		return ""
	}
	progress := &s.mcpStartup
	if progress.status == nil {
		progress.status = make(map[mcpStartupKey]string)
	}
	key := mcpStartupKey{thread: *notice.Thread, server: sha256.Sum256([]byte(notice.Name))}
	if _, exists := progress.status[key]; !exists && len(progress.status) >= maxStartupServers {
		progress.overflow = true
	} else {
		progress.status[key] = notice.Status
	}
	s.publishMCPStartupLocked()
	return ""
}

func (s *Supervisor) publishMCPStartupLocked() {
	progress := &s.mcpStartup
	if !s.lifecycle.active || s.state == providersession.StateDisconnected ||
		progress.labels >= maxStartupLabels || len(progress.status) == 0 {
		return
	}
	counts := make(map[string]int)
	for key, status := range progress.status {
		if key.thread == s.lifecycle.threadID {
			counts[status]++
		}
	}
	if len(counts) == 0 {
		return
	}
	label := "MCP startup"
	for _, status := range []string{"ready", "starting", "failed", "awaiting sign-in", "cancelled"} {
		if n := counts[status]; n > 0 {
			label += " · " + strconv.Itoa(n) + " " + status
		}
	}
	if progress.overflow {
		label += " · Partial counts"
	}
	if label == progress.lastLabel {
		return
	}
	progress.labels++
	if progress.labels == maxStartupLabels {
		label += " · Further updates omitted"
	}
	progress.lastLabel = label
	s.publishTransientUpdateLocked(TransientActivity{Tool: label})
}
