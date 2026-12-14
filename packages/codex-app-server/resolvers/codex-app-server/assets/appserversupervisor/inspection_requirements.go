package appserversupervisor

import (
	"encoding/json"
	"slices"
	"strings"
)

// Project a fixed vocabulary only. Profile names, model rules, feature keys
// and future configuration fields can contain organization-specific data.
func projectConfigRequirements(raw json.RawMessage) ([]InspectionOption, error) {
	var response map[string]json.RawMessage
	if !uniqueJSONObjectKeys(raw, "requirements") || json.Unmarshal(raw, &response) != nil {
		return nil, errInspectionResponse
	}
	requirements := response["requirements"]
	if string(requirements) == "null" {
		return []InspectionOption{{ID: "summary", Text: "No managed requirements reported."}}, nil
	}

	var fields map[string]json.RawMessage
	if !uniqueJSONObjectKeys(requirements, "allowedApprovalPolicies", "allowedSandboxModes",
		"allowedWebSearchModes", "allowedWindowsSandboxImplementations",
		"allowManagedHooksOnly", "allowRemoteControl", "allowAppshots", "enforceResidency") ||
		json.Unmarshal(requirements, &fields) != nil {
		return nil, errInspectionResponse
	}

	var rows []InspectionOption
	for _, policy := range []struct {
		key    string
		label  string
		values []string
	}{
		{"allowedApprovalPolicies", "Approval policies", []string{"untrusted", "on-request", "never"}},
		{"allowedSandboxModes", "Sandbox modes", []string{"read-only", "workspace-write", "danger-full-access"}},
		{"allowedWebSearchModes", "Web search modes", []string{"disabled", "cached", "indexed", "live"}},
		{"allowedWindowsSandboxImplementations", "Windows sandbox implementations", []string{"elevated", "unelevated"}},
	} {
		value := fields[policy.key]
		if value == nil || string(value) == "null" {
			continue
		}
		description, err := describeAllowedModes(value, policy.values, policy.key == "allowedApprovalPolicies")
		if err != nil {
			return nil, err
		}
		rows = append(rows, InspectionOption{ID: policy.key, Text: policy.label + " · " + description})
	}

	for _, flag := range []struct{ key, label string }{
		{"allowManagedHooksOnly", "Managed hooks only"},
		{"allowRemoteControl", "Remote control allowed"},
		{"allowAppshots", "Appshots allowed"},
	} {
		value := fields[flag.key]
		if value == nil || string(value) == "null" {
			continue
		}
		var enabled bool
		if json.Unmarshal(value, &enabled) != nil {
			return nil, errInspectionResponse
		}
		description := "No"
		if enabled {
			description = "Yes"
		}
		rows = append(rows, InspectionOption{ID: flag.key, Text: flag.label + " · " + description})
	}
	if residency := fields["enforceResidency"]; residency != nil && string(residency) != "null" {
		var region string
		if json.Unmarshal(residency, &region) != nil || region != "us" {
			return nil, errInspectionResponse
		}
		rows = append(rows, InspectionOption{ID: "enforceResidency", Text: "Required data residency · US"})
	}
	if len(rows) == 0 {
		rows = append(rows, InspectionOption{ID: "summary", Text: "Managed requirements returned. No supported fields to display."})
	}
	return rows, nil
}

func describeAllowedModes(raw json.RawMessage, allowed []string, approvals bool) (string, error) {
	var entries []json.RawMessage
	if json.Unmarshal(raw, &entries) != nil || len(entries) > 32 {
		return "", errInspectionResponse
	}
	if len(entries) == 0 {
		return "Empty list", nil
	}
	var labels []string
	for _, entry := range entries {
		var mode string
		if approvals && entry[0] == '{' {
			if !validGranularPolicy(entry) {
				return "", errInspectionResponse
			}
			mode = "granular (details omitted)"
		} else if json.Unmarshal(entry, &mode) != nil || !slices.Contains(allowed, mode) {
			return "", errInspectionResponse
		}
		if !slices.Contains(labels, mode) {
			labels = append(labels, mode)
		}
	}
	return strings.Join(labels, ", "), nil
}

func validGranularPolicy(raw json.RawMessage) bool {
	var policy map[string]json.RawMessage
	if !uniqueJSONObjectKeys(raw, "granular") || json.Unmarshal(raw, &policy) != nil || len(policy) != 1 {
		return false
	}
	var flags map[string]*bool
	if !uniqueJSONObjectKeys(policy["granular"], "rules", "sandbox_approval", "mcp_elicitations",
		"request_permissions", "skill_approval") || json.Unmarshal(policy["granular"], &flags) != nil {
		return false
	}
	for _, value := range flags {
		if value == nil {
			return false
		}
	}
	return flags["rules"] != nil && flags["sandbox_approval"] != nil && flags["mcp_elicitations"] != nil
}
