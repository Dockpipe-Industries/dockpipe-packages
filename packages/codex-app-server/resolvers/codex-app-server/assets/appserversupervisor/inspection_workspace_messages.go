package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
)

func projectWorkspaceMessages(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		FeatureEnabled *bool             `json:"featureEnabled"`
		Messages       []json.RawMessage `json:"messages"`
	}
	if !uniqueJSONObjectKeys(raw, "featureEnabled", "messages") || json.Unmarshal(raw, &response) != nil ||
		response.FeatureEnabled == nil || response.Messages == nil || len(response.Messages) > maxInspectionRows {
		return nil, errInspectionResponse
	}
	if !*response.FeatureEnabled {
		return []InspectionOption{{ID: "disabled", Text: "Workspace messages are unavailable for this account."}}, nil
	}

	var options []InspectionOption
	seen := make(map[string]bool)
	for _, item := range response.Messages {
		var message struct {
			ID         string `json:"messageId"`
			Type       string `json:"messageType"`
			Body       string `json:"messageBody"`
			ArchivedAt *int64 `json:"archivedAt"`
			CreatedAt  *int64 `json:"createdAt"`
		}
		if !uniqueJSONObjectKeys(item, "messageId", "messageType", "messageBody", "archivedAt", "createdAt") ||
			json.Unmarshal(item, &message) != nil || strings.TrimSpace(message.ID) == "" ||
			!validToolText(message.ID, 256) || seen[message.ID] || strings.TrimSpace(message.Body) == "" {
			return nil, errInspectionResponse
		}
		seen[message.ID] = true

		var label string
		switch message.Type {
		case "headline":
			label = "Headline"
		case "announcement":
			label = "Announcement"
		case "unknown":
			label = "Message"
		default:
			return nil, errInspectionResponse
		}
		text := label + " · " + message.Body
		if !validToolText(text, 4096) {
			return nil, errInspectionResponse
		}
		if message.ArchivedAt == nil {
			options = append(options, InspectionOption{ID: fmt.Sprintf("message-%d", len(options)+1), Text: text})
		}
	}
	if len(options) == 0 {
		return []InspectionOption{{ID: "empty", Text: "No active workspace messages."}}, nil
	}
	return options, nil
}
