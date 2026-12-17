package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestHookSnapshotBoundaries(t *testing.T) {
	const hook = `{"eventName":"preToolUse","handlerType":"agent","source":"project","trustStatus":"modified","enabled":false,"isManaged":true,"timeoutSec":10}`
	makeEntry := func(count int) string {
		rows := strings.TrimSuffix(strings.Repeat(hook+",", count), ",")
		return `{"cwd":"work","warnings":[],"errors":[{"message":"private","path":"private"}],"hooks":[` + rows + `]}`
	}
	project := func(entry string) ([]InspectionOption, error) {
		return projectHooks(json.RawMessage(`{"data":[`+entry+`]}`), "work")
	}
	rows, err := project(makeEntry(0))
	if err != nil || len(rows) != 1 || rows[0].Text != "Hooks: 0 · Warnings: 0 · Errors: 1" {
		t.Fatalf("empty snapshot lost diagnostics: %v %v", rows, err)
	}
	rows, err = project(makeEntry(maxInspectionRows - 1))
	if err != nil || len(rows) != maxInspectionRows || rows[1].Text != "preToolUse · agent · project\nDisabled · Managed · Trust: modified · Timeout: 10 s" {
		t.Fatalf("bounded snapshot failed: %d %v", len(rows), err)
	}
	entry := makeEntry(1)
	for name, invalid := range map[string]string{
		"wrong workspace":     strings.Replace(entry, "work", "other", 1),
		"multiple workspaces": entry + "," + entry,
		"missing workspace":   "",
		"over limit":          makeEntry(maxInspectionRows),
		"null hooks":          strings.Replace(entry, "["+hook+"]", "null", 1),
		"duplicate enabled":   strings.Replace(entry, `"enabled":false`, `"enabled":false,"enabled":true`, 1),
		"unknown trust":       strings.Replace(entry, "modified", "private", 1),
		"unknown source":      strings.Replace(entry, "project", "private", 1),
		"unknown event":       strings.Replace(entry, "preToolUse", "private", 1),
		"invalid timeout":     strings.Replace(entry, ":10", ":-1", 1),
		"null enabled":        strings.Replace(entry, "false", "null", 1),
	} {
		t.Run(name, func(t *testing.T) {
			if result, err := project(invalid); err != errInspectionResponse || result != nil {
				t.Fatalf("expected no partial snapshot, got %v %v", result, err)
			}
		})
	}
}
