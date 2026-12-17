package appserversupervisor

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"testing"
)

func TestMeteredQuotaOrderAndDefaultMirror(t *testing.T) {
	raw := json.RawMessage(`{
		"rateLimits":{"limitId":"other","primary":{"usedPercent":30}},
		"rateLimitsByLimitId":{
			"z":{"secondary":{"usedPercent":100}},
			"other":{"limitId":"other","primary":{"usedPercent":30}},
			"empty":{"credits":{"balance":"private"}},
			"a":{"limitName":"private","primary":{"usedPercent":0,"resetsAt":0}}
		}
	}`)
	rows, err := projectInspectionUsage(raw)
	want := []InspectionOption{
		{ID: "primary", Text: "Primary window · 70% remaining"},
		{ID: "quota-1-primary", Text: "Additional quota 1 · Primary window · 100% remaining · Reset 1970-01-01 00:00:00 UTC"},
		{ID: "quota-2-secondary", Text: "Additional quota 2 · Secondary window · 0% remaining"},
	}
	if err != nil || !reflect.DeepEqual(rows, want) {
		t.Fatalf("unexpected quota rows: %+v, %v", rows, err)
	}
}

func TestMeteredQuotaValidationIsAtomic(t *testing.T) {
	for _, buckets := range []string{
		`{"codex":{"primary":{"usedPercent":30}}}`,
		`{"extra":{"limitId":"wrong"}}`,
		`{"extra":{"LimitId":"extra"}}`,
		`{"extra":{},"extra":{}}`,
		`{"extra":{"secondary":{"usedPercent":101}}}`,
		`{"extra":{"primary":{"usedPercent":30,"resetsAt":-1}}}`,
		`{"extra":null}`, `{"":{}}`, `[]`,
	} {
		raw := fmt.Sprintf(`{"rateLimits":{"primary":{"usedPercent":0}},"rateLimitsByLimitId":%s}`, buckets)
		rows, err := projectInspectionUsage(json.RawMessage(raw))
		if !errors.Is(err, errInspectionResponse) || rows != nil {
			t.Errorf("accepted invalid quota map %s: %+v, %v", buckets, rows, err)
		}
	}
}

func TestMeteredQuotaRowLimit(t *testing.T) {
	buckets := make(map[string]any)
	for index := 0; index < maxInspectionRows; index++ {
		buckets[fmt.Sprint(index)] = map[string]any{"primary": map[string]int{"usedPercent": 10}}
	}
	response := map[string]any{"rateLimits": map[string]any{}, "rateLimitsByLimitId": buckets}
	raw, err := json.Marshal(response)
	if err != nil {
		t.Fatal(err)
	}
	rows, err := projectInspectionUsage(raw)
	if err != nil || len(rows) != maxInspectionRows {
		t.Fatalf("expected full quota snapshot, got %d rows, %v", len(rows), err)
	}

	response["rateLimits"] = map[string]string{"rateLimitReachedType": "rate_limit_reached"}
	raw, err = json.Marshal(response)
	if err != nil {
		t.Fatal(err)
	}
	rows, err = projectInspectionUsage(raw)
	if !errors.Is(err, errInspectionResponse) || rows != nil {
		t.Fatalf("accepted oversized snapshot: %+v, %v", rows, err)
	}
}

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
