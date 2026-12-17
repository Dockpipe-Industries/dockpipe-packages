package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestWindowsReadinessAllowsOnlyKnownStatuses(t *testing.T) {
	for status, label := range map[string]string{
		"ready":          "Ready",
		"notConfigured":  "Not configured",
		"updateRequired": "Update required",
	} {
		raw := fmt.Sprintf(`{"status":%q,"detail":"private"}`, status)
		rows, err := projectWindowsReadiness(json.RawMessage(raw))
		if err != nil || len(rows) != 1 || rows[0].Text != "Windows sandbox · "+label {
			t.Fatalf("unexpected readiness %v (%v)", rows, err)
		}
	}
	for _, raw := range []string{
		`{}`, `{"status":null}`, `{"status":false}`, `{"status":"unknown"}`,
		`{"status":"ready","status":"notConfigured"}`, `{"Status":"ready"}`,
	} {
		if rows, err := projectWindowsReadiness(json.RawMessage(raw)); err == nil || len(rows) != 0 {
			t.Fatalf("accepted invalid readiness %s", raw)
		}
	}
}

func TestPermissionProfilesKeepDistinctNativeAndCustomIDs(t *testing.T) {
	raw := json.RawMessage(`{"data":[
        {"id":":workspace","allowed":true,"description":"private"},
        {"id":"workspace","allowed":false,"description":null}
    ],"nextCursor":null}`)
	rows, err := projectPermissionProfiles(raw)
	if err != nil || len(rows) != 2 || rows[0].ID == rows[1].ID ||
		rows[0].Text != ":workspace · Selectable" || rows[1].Text != "workspace · Restricted" {
		t.Fatalf("unexpected profiles %v (%v)", rows, err)
	}
	empty, err := projectPermissionProfiles(json.RawMessage(`{"data":[]}`))
	if err != nil || len(empty) != 0 {
		t.Fatalf("unexpected empty result %v (%v)", empty, err)
	}
}

func TestPermissionProfilesRejectIncompleteOrAmbiguousLists(t *testing.T) {
	for _, input := range []string{
		`{}`, `{"data":null}`, `{"data":[],"Data":[]}`,
		`{"data":[],"nextCursor":"more"}`, `{"data":[],"nextCursor":false}`,
		`{"data":[{"id":"a","allowed":true},{"id":"a","allowed":false}]}`,
		`{"data":[{"id":"a","allowed":true,"Allowed":false}]}`,
		`{"data":[{"id":"a","allowed":true,"id":"b"}]}`,
		`{"data":[{"id":"a"}]}`, `{"data":[{"id":"a","allowed":null}]}`,
		`{"data":[{"id":"a","allowed":"true"}]}`,
		`{"data":[{"id":":","allowed":true}]}`,
		`{"data":[{"id":"a\nb","allowed":true}]}`,
		`{"data":[{"id":"a\u202eb","allowed":true}]}`,
		`{"data":[{"id":"/private/path","allowed":true}]}`,
		`{"data":[{"id":"` + strings.Repeat("x", 129) + `","allowed":true}]}`,
	} {
		if rows, err := projectPermissionProfiles(json.RawMessage(input)); err != errInspectionResponse || len(rows) != 0 {
			t.Errorf("accepted %s: %v (%v)", input, rows, err)
		}
	}
}

func TestPermissionProfileLimit(t *testing.T) {
	var profiles []string
	for index := 0; index <= maxInspectionRows; index++ {
		profiles = append(profiles, fmt.Sprintf(`{"id":"p%d","allowed":true}`, index))
	}
	for _, count := range []int{maxInspectionRows, maxInspectionRows + 1} {
		raw := json.RawMessage(`{"data":[` + strings.Join(profiles[:count], ",") + `]}`)
		rows, err := projectPermissionProfiles(raw)
		if count == maxInspectionRows {
			if err != nil || len(rows) != count {
				t.Fatalf("expected full list, got %d (%v)", len(rows), err)
			}
		} else if err != errInspectionResponse || len(rows) != 0 {
			t.Fatalf("oversized result produced %d profiles (%v)", len(rows), err)
		}
	}
}
