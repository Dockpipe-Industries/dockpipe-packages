package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestManagedRequirementsProjectOnlyKnownPolicies(t *testing.T) {
	raw := json.RawMessage(`{"requirements":{
        "allowedApprovalPolicies":["on-request",{"granular":{"rules":false,"mcp_elicitations":true,"sandbox_approval":true}}],
        "allowedSandboxModes":["read-only","workspace-write"],
        "allowedWebSearchModes":[],
        "allowedWindowsSandboxImplementations":["unelevated"],
        "allowManagedHooksOnly":true,
        "allowRemoteControl":false,
        "allowAppshots":null,
        "enforceResidency":"us",
        "defaultPermissions":"private",
        "featureRequirements":{"private":true}
    }}`)
	rows, err := projectConfigRequirements(raw)
	expected := []string{
		"Approval policies · on-request, granular (details omitted)",
		"Sandbox modes · read-only, workspace-write",
		"Web search modes · Empty list",
		"Windows sandbox implementations · unelevated",
		"Managed hooks only · Yes",
		"Remote control allowed · No",
		"Required data residency · US",
	}
	if err != nil || len(rows) != len(expected) {
		t.Fatalf("unexpected projection %v (%v)", rows, err)
	}
	for index, row := range rows {
		if row.Text != expected[index] || strings.Contains(row.ID, "private") {
			t.Errorf("unexpected row %+v", row)
		}
	}
}

func TestManagedRequirementsDistinguishNullFromHiddenFields(t *testing.T) {
	for value, expected := range map[string]string{
		"null":                             "No managed requirements reported.",
		`{"defaultPermissions":"private"}`: "Managed requirements returned. No supported fields to display.",
	} {
		rows, err := projectConfigRequirements(json.RawMessage(`{"requirements":` + value + "}"))
		if err != nil || len(rows) != 1 || rows[0].Text != expected {
			t.Errorf("unexpected projection %v (%v)", rows, err)
		}
	}
}

func TestManagedRequirementsRejectAmbiguousOrMalformedResults(t *testing.T) {
	for _, raw := range []string{
		`{}`, `null`, `{"requirements":[]}`,
		`{"requirements":null,"Requirements":{}}`,
		`{"requirements":{"allowRemoteControl":true,"allowRemoteControl":false}}`,
		`{"requirements":{"AllowManagedHooksOnly":false}}`,
		`{"requirements":{"allowAppshots":"false"}}`,
		`{"requirements":{"enforceResidency":"private"}}`,
		`{"requirements":{"allowedWebSearchModes":[null]}}`,
		`{"requirements":{"allowedApprovalPolicies":[{"granular":{}}]}}`,
		`{"requirements":{"allowedApprovalPolicies":[{"granular":{"rules":true,"rules":false,"mcp_elicitations":true,"sandbox_approval":true}}]}}`,
		`{"requirements":{"allowedSandboxModes":["read-only","private"]}}`,
		`{"requirements":{"allowedSandboxModes":[` + strings.Repeat(`"read-only",`, 32) + `"read-only"]}}`,
	} {
		rows, err := projectConfigRequirements(json.RawMessage(raw))
		if err != errInspectionResponse || len(rows) != 0 {
			t.Errorf("accepted %s: %v (%v)", raw, rows, err)
		}
	}
}
