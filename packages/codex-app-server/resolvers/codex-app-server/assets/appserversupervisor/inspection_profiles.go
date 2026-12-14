package appserversupervisor

import (
	"encoding/json"
	"strconv"
	"strings"
)

func projectWindowsReadiness(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		Status string `json:"status"`
	}
	if !uniqueJSONObjectKeys(raw, "status") || json.Unmarshal(raw, &response) != nil {
		return nil, errInspectionResponse
	}
	var label string
	switch response.Status {
	case "ready":
		label = "Ready"
	case "notConfigured":
		label = "Not configured"
	case "updateRequired":
		label = "Update required"
	default:
		return nil, errInspectionResponse
	}
	return []InspectionOption{{ID: "windows-readiness", Text: "Windows sandbox · " + label}}, nil
}

// Profile names are shown only in this explicit lookup. Keep descriptions
// and configuration private. An allowed profile need not be active.
func projectPermissionProfiles(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		Data       []json.RawMessage `json:"data"`
		NextCursor json.RawMessage   `json:"nextCursor"`
	}
	if !uniqueJSONObjectKeys(raw, "data", "nextCursor") || json.Unmarshal(raw, &response) != nil ||
		response.Data == nil || len(response.Data) > maxInspectionRows || catalogHasNextPage(response.NextCursor) {
		return nil, errInspectionResponse
	}
	rows := make([]InspectionOption, 0, len(response.Data))
	seen := make(map[string]bool, len(response.Data))
	for index, entry := range response.Data {
		var profile struct {
			ID      string `json:"id"`
			Allowed *bool  `json:"allowed"`
		}
		if !uniqueJSONObjectKeys(entry, "id", "allowed") || json.Unmarshal(entry, &profile) != nil ||
			profile.Allowed == nil || seen[profile.ID] || !validID(strings.TrimPrefix(profile.ID, ":")) {
			return nil, errInspectionResponse
		}
		seen[profile.ID] = true
		status := "Restricted"
		if *profile.Allowed {
			status = "Selectable"
		}
		rows = append(rows, InspectionOption{
			ID:   "profile-" + strconv.Itoa(index+1),
			Text: profile.ID + " · " + status,
		})
	}
	return rows, nil
}
