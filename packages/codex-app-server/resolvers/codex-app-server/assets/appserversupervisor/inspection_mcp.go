package appserversupervisor

import (
	"encoding/json"
	"strconv"
	"strings"
	"unicode"
)

// The status call may initialize configured servers. Its result is a snapshot,
// not a connectivity guarantee. Never forward server metadata or tool schemas.
func projectMCPStatus(raw json.RawMessage) ([]InspectionOption, error) {
	return projectMCPInventory(raw, false)
}

func projectMCPInventory(raw json.RawMessage, includeResources bool) ([]InspectionOption, error) {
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
		if includeResources {
			var err error
			options, err = appendMCPNames(options, server.Name, "Resource", "uri", server.Resources)
			if err != nil {
				return nil, err
			}
			options, err = appendMCPNames(options, server.Name, "Template", "uriTemplate", server.Templates)
			if err != nil {
				return nil, err
			}
			continue
		}
		label := server.Name + " · " + auth + " · Tools: " + strconv.Itoa(len(tools))
		options = append(options, InspectionOption{ID: server.Name, Text: label})
	}
	return options, nil
}

// Resource identifiers may include private paths or query parameters. Use
// snapshot-local row numbers and never expose the URI as a selection target.
func appendMCPNames(options []InspectionOption, server, kind, uriKey string, rows []json.RawMessage) ([]InspectionOption, error) {
	if len(rows) > maxInspectionRows-len(options) {
		return nil, errInspectionResponse
	}
	for _, row := range rows {
		var fields map[string]json.RawMessage
		var name, uri string
		if !uniqueJSONObjectKeys(row, "name", uriKey) || json.Unmarshal(row, &fields) != nil ||
			json.Unmarshal(fields["name"], &name) != nil || json.Unmarshal(fields[uriKey], &uri) != nil ||
			strings.TrimSpace(uri) == "" || len(name) > 128 || strings.TrimSpace(name) == "" {
			return nil, errInspectionResponse
		}
		for _, character := range name {
			if !unicode.IsPrint(character) {
				return nil, errInspectionResponse
			}
		}
		options = append(options, InspectionOption{
			ID:   "resource-" + strconv.Itoa(len(options)+1),
			Text: server + " · " + kind + " · " + name,
		})
	}
	return options, nil
}
