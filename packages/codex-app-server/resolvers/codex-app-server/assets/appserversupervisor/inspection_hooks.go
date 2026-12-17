package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"slices"
	"strconv"
)

// Keep one row for diagnostics, even when no hooks could be loaded.
func projectHooks(raw json.RawMessage, workspace string) ([]InspectionOption, error) {
	var response struct {
		Data []json.RawMessage `json:"data"`
	}
	if !uniqueJSONObjectKeys(raw, "data") || json.Unmarshal(raw, &response) != nil || len(response.Data) != 1 {
		return nil, errInspectionResponse
	}

	entry := response.Data[0]
	var snapshot struct {
		Cwd      string            `json:"cwd"`
		Hooks    []json.RawMessage `json:"hooks"`
		Warnings []string          `json:"warnings"`
		Errors   []json.RawMessage `json:"errors"`
	}
	if !uniqueJSONObjectKeys(entry, "cwd", "hooks", "warnings", "errors") ||
		json.Unmarshal(entry, &snapshot) != nil || workspace == "" || snapshot.Cwd != workspace ||
		snapshot.Warnings == nil || snapshot.Errors == nil || snapshot.Hooks == nil ||
		len(snapshot.Hooks) >= maxInspectionRows {
		return nil, errInspectionResponse
	}

	// Commands, matchers, paths and diagnostic text can contain private data.
	summary := fmt.Sprintf("Hooks: %d · Warnings: %d · Errors: %d",
		len(snapshot.Hooks), len(snapshot.Warnings), len(snapshot.Errors))
	options := []InspectionOption{{ID: "hook-summary", Text: summary}}
	for index, hook := range snapshot.Hooks {
		label, err := hookLabel(hook)
		if err != nil {
			return nil, err
		}
		options = append(options, InspectionOption{
			ID:   "hook-" + strconv.Itoa(index+1),
			Text: label,
		})
	}
	return options, nil
}

func hookLabel(raw json.RawMessage) (string, error) {
	var hook struct {
		Event   string  `json:"eventName"`
		Handler string  `json:"handlerType"`
		Source  string  `json:"source"`
		Trust   string  `json:"trustStatus"`
		Enabled *bool   `json:"enabled"`
		Managed *bool   `json:"isManaged"`
		Timeout *uint64 `json:"timeoutSec"`
	}
	sources := []string{
		"system", "user", "project", "mdm", "sessionFlags", "plugin", "cloudRequirements",
		"cloudManagedConfig", "legacyManagedConfigFile", "legacyManagedConfigMdm", "unknown",
	}
	if !uniqueJSONObjectKeys(raw, "eventName", "handlerType", "source", "trustStatus", "enabled", "isManaged", "timeoutSec") ||
		json.Unmarshal(raw, &hook) != nil || hook.Enabled == nil || hook.Managed == nil || hook.Timeout == nil ||
		hookEventLabel(hook.Event) == "" || !slices.Contains(sources, hook.Source) ||
		!slices.Contains([]string{"command", "prompt", "agent"}, hook.Handler) ||
		!slices.Contains([]string{"managed", "untrusted", "trusted", "modified"}, hook.Trust) {
		return "", errInspectionResponse
	}

	state := "Disabled"
	if *hook.Enabled {
		state = "Enabled"
	}
	if *hook.Managed {
		state += " · Managed"
	}
	return fmt.Sprintf("%s · %s · %s\n%s · Trust: %s · Timeout: %d s",
		hook.Event, hook.Handler, hook.Source, state, hook.Trust, *hook.Timeout), nil
}
