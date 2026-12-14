package appserversupervisor

import (
	"encoding/json"
	"strconv"
)

// The status call may initialize configured servers. Its result is a snapshot,
// not a connectivity guarantee. Never forward server metadata or tool schemas.
func projectMCPStatus(raw json.RawMessage) ([]InspectionOption, error) {
	fields, ok := objectFields(raw, "data", "nextCursor")
	if !ok || catalogHasNextPage(fields["nextCursor"]) {
		return nil, errInspectionResponse
	}
	var rows []json.RawMessage
	if json.Unmarshal(fields["data"], &rows) != nil || rows == nil || len(rows) > maxInspectionRows {
		return nil, errInspectionResponse
	}
	seen := make(map[string]bool, len(rows))
	options := make([]InspectionOption, 0, len(rows))
	for _, row := range rows {
		var server struct {
			Name      string            `json:"name"`
			Auth      string            `json:"authStatus"`
			Tools     json.RawMessage   `json:"tools"`
			Resources []json.RawMessage `json:"resources"`
			Templates []json.RawMessage `json:"resourceTemplates"`
		}
		if !uniqueJSONObjectKeys(row, "name", "authStatus", "tools", "resources", "resourceTemplates") ||
			json.Unmarshal(row, &server) != nil || !validConfigName(server.Name) || seen[server.Name] ||
			server.Resources == nil || server.Templates == nil {
			return nil, errInspectionResponse
		}
		seen[server.Name] = true
		var tools map[string]json.RawMessage
		if !uniqueJSONObjectKeys(server.Tools) || json.Unmarshal(server.Tools, &tools) != nil {
			return nil, errInspectionResponse
		}
		var auth string
		switch server.Auth {
		case "unsupported":
			auth = "Authentication unsupported"
		case "notLoggedIn":
			auth = "Not signed in"
		case "bearerToken":
			auth = "Bearer token configured"
		case "oAuth":
			auth = "OAuth"
		default:
			return nil, errInspectionResponse
		}
		label := server.Name + " · " + auth + " · Tools: " + strconv.Itoa(len(tools))
		options = append(options, InspectionOption{ID: server.Name, Text: label})
	}
	return options, nil
}
