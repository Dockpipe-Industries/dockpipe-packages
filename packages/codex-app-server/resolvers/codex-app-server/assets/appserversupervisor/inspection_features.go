package appserversupervisor

import (
	"encoding/json"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// Keep a complete flag snapshot within the existing option count and size limits.
const (
	flagsPerOption  = 4
	maxFeatureFlags = maxInspectionRows * flagsPerOption
)

var featureKey = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$`)

func featureState(enabled bool) string {
	if enabled {
		return "On"
	}
	return "Off"
}

func projectFeatureFlags(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		Data       []json.RawMessage `json:"data"`
		NextCursor json.RawMessage   `json:"nextCursor"`
	}
	if !uniqueJSONObjectKeys(raw, "data", "nextCursor") || json.Unmarshal(raw, &response) != nil ||
		response.Data == nil || len(response.Data) > maxFeatureFlags || catalogHasNextPage(response.NextCursor) {
		return nil, errInspectionResponse
	}

	stages := map[string]string{
		"beta":             "Beta",
		"underDevelopment": "Under development",
		"stable":           "Stable",
		"deprecated":       "Deprecated",
		"removed":          "Removed",
	}
	seen := make(map[string]bool, len(response.Data))
	lines := make([]string, 0, len(response.Data))
	for _, entry := range response.Data {
		var flag struct {
			Name           string `json:"name"`
			Stage          string `json:"stage"`
			Enabled        *bool  `json:"enabled"`
			DefaultEnabled *bool  `json:"defaultEnabled"`
		}
		if !uniqueJSONObjectKeys(entry, "name", "stage", "enabled", "defaultEnabled") ||
			json.Unmarshal(entry, &flag) != nil || !featureKey.MatchString(flag.Name) || seen[flag.Name] ||
			stages[flag.Stage] == "" || flag.Enabled == nil || flag.DefaultEnabled == nil {
			return nil, errInspectionResponse
		}
		seen[flag.Name] = true
		label := flag.Name + " · " + stages[flag.Stage] + " · " + featureState(*flag.Enabled)
		lines = append(lines, label+" (default "+featureState(*flag.DefaultEnabled)+")")
	}

	slices.Sort(lines)
	var options []InspectionOption
	for start := 0; start < len(lines); start += flagsPerOption {
		end := min(start+flagsPerOption, len(lines))
		options = append(options, InspectionOption{
			ID:   "flags-" + strconv.Itoa(len(options)+1),
			Text: strings.Join(lines[start:end], "\n"),
		})
	}
	return options, nil
}
