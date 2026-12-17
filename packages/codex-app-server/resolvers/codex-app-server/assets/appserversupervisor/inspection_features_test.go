package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestFeatureFlagsBoundedCompleteSnapshot(t *testing.T) {
	var entries []string
	for index := maxFeatureFlags; index > 0; index-- {
		entries = append(entries, fmt.Sprintf(
			`{"name":"flag_%03d","stage":"underDevelopment","enabled":false,"defaultEnabled":true}`, index))
	}
	snapshot := `{"data":[` + strings.Join(entries, ",") + `]}`
	options, err := projectFeatureFlags(json.RawMessage(snapshot))
	if err != nil || len(options) != maxInspectionRows {
		t.Fatalf("full feature list returned %d rows with %v", len(options), err)
	}
	for index, option := range options {
		lines := strings.Split(option.Text, "\n")
		if len(lines) != flagsPerOption || len(option.Text) > 4096 {
			t.Fatal("invalid feature group")
		}
		for offset, line := range lines {
			number := index*flagsPerOption + offset + 1
			want := fmt.Sprintf("flag_%03d · Under development · Off (default On)", number)
			if line != want {
				t.Errorf("got %q, want %q", line, want)
			}
		}
	}

	overflow := strings.Replace(snapshot, "[", `[{"name":"extra","stage":"stable","enabled":true,"defaultEnabled":true},`, 1)
	if _, err := projectFeatureFlags(json.RawMessage(overflow)); err == nil {
		t.Fatal("accepted oversized feature list")
	}
}

func TestFeatureFlagsRejectIncompleteOrAmbiguousSettings(t *testing.T) {
	const flag = `{"name":"example","stage":"stable","enabled":false,"defaultEnabled":true}`
	for _, invalid := range []string{
		`{}`, `{"data":null}`, `{"data":[],"nextCursor":"more"}`,
		`{"data":[` + flag + "," + flag + `]}`,
		`{"data":[{"name":"example","stage":"stable","enabled":false}]}`,
		`{"data":[{"name":"example","stage":"stable","enabled":null,"defaultEnabled":false}]}`,
		`{"data":[{"name":"example","stage":"unknown","enabled":true,"defaultEnabled":false}]}`,
		`{"data":[{"name":"bad\nkey","stage":"stable","enabled":true,"defaultEnabled":false}]}`,
		`{"data":[{"name":"example","stage":"stable","enabled":true,"Enabled":false,"defaultEnabled":true}]}`,
	} {
		if rows, err := projectFeatureFlags(json.RawMessage(invalid)); err == nil || len(rows) != 0 {
			t.Errorf("accepted %s", invalid)
		}
	}
}

func TestFeatureFlagsDistinguishInspectionOverrides(t *testing.T) {
	options, err := projectFeatureFlags(json.RawMessage(`{"data":[
		{"name":"hooks","stage":"stable","enabled":false,"defaultEnabled":true},
		{"name":"other","stage":"stable","enabled":false,"defaultEnabled":true}
	]}`))
	if err != nil || len(options) != 1 {
		t.Fatalf("project features: %v, %v", options, err)
	}
	want := "hooks · Stable · Forced off for inspection (default On)\nother · Stable · Off (default On)"
	if options[0].Text != want {
		t.Fatalf("got %q, want %q", options[0].Text, want)
	}
}
