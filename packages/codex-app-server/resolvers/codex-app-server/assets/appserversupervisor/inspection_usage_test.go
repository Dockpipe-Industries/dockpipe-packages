package appserversupervisor

import (
	"encoding/json"
	"errors"
	"fmt"
	"testing"
)

func TestUsageResetProjection(t *testing.T) {
	for _, test := range []struct {
		reset string
		want  string
	}{
		{"null", "Secondary window · 0% remaining"},
		{"0", "Secondary window · 0% remaining · Reset 1970-01-01 00:00:00 UTC"},
		{"253402300799", "Secondary window · 0% remaining · Reset 9999-12-31 23:59:59 UTC"},
	} {
		t.Run(test.reset, func(t *testing.T) {
			raw := fmt.Sprintf(`{"rateLimits":{
				"rateLimitReachedType":"private unknown value",
				"credits":{"balance":"private balance"},
				"secondary":{"usedPercent":100,"resetsAt":%s}
			}}`, test.reset)
			options, err := projectInspectionUsage(json.RawMessage(raw))
			if err != nil || len(options) != 1 || options[0].ID != "secondary" || options[0].Text != test.want {
				t.Fatalf("unexpected usage projection: %+v, %v", options, err)
			}
		})
	}
}

func TestUsageRejectsInvalidResetWithoutPartialRows(t *testing.T) {
	for _, reset := range []string{"-1", "253402300800", "1.5", `"100"`, "true", `0,"resetsAt":1`, `0,"ResetsAt":1`} {
		raw := fmt.Sprintf(`{"rateLimits":{
			"rateLimitReachedType":"rate_limit_reached",
			"primary":{"usedPercent":0},
			"secondary":{"usedPercent":75,"resetsAt":%s}
		}}`, reset)
		options, err := projectInspectionUsage(json.RawMessage(raw))
		if !errors.Is(err, errInspectionResponse) || options != nil {
			t.Errorf("reset %s returned %+v, %v", reset, options, err)
		}
	}
}

func TestUsageRecognizesWorkspaceLimitsWithoutWindowDetails(t *testing.T) {
	for reason, want := range map[string]string{
		"workspace_owner_credits_depleted":     "Workspace owner credits depleted",
		"workspace_member_credits_depleted":    "Workspace member credits depleted",
		"workspace_owner_usage_limit_reached":  "Workspace owner usage limit reached",
		"workspace_member_usage_limit_reached": "Workspace member usage limit reached",
	} {
		raw := fmt.Sprintf(`{"rateLimits":{"rateLimitReachedType":%q}}`, reason)
		options, err := projectInspectionUsage(json.RawMessage(raw))
		if err != nil || len(options) != 1 || options[0].ID != "limit" || options[0].Text != want {
			t.Errorf("reason %s returned %+v, %v", reason, options, err)
		}
	}
}
