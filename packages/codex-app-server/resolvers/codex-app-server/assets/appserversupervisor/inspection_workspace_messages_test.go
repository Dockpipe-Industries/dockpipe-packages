package appserversupervisor

import (
	"fmt"
	"strings"
	"testing"
)

func TestWorkspaceMessagesSnapshot(t *testing.T) {
	const message = `{"messageId":"private","messageType":"unknown","messageBody":"<b>Notice</b>","archivedAt":null}`
	for _, test := range []struct {
		raw  string
		want string
	}{
		{`{"featureEnabled":true,"messages":[` + message + `]}`, "Message · <b>Notice</b>"},
		{`{"featureEnabled":false,"messages":[` + message + `]}`, "Workspace messages are unavailable for this account."},
		{`{"featureEnabled":true,"messages":[]}`, "No active workspace messages."},
	} {
		options, err := projectWorkspaceMessages([]byte(test.raw))
		if err != nil || len(options) != 1 || options[0].Text != test.want || options[0].ID == "private" {
			t.Fatalf("unexpected projection: %+v, %v", options, err)
		}
	}
}

func TestWorkspaceMessagesRejectInvalidSnapshot(t *testing.T) {
	const message = `{"messageId":"one","messageType":"headline","messageBody":"notice"}`
	var rows []string
	for i := 0; i <= maxInspectionRows; i++ {
		rows = append(rows, strings.Replace(message, "one", fmt.Sprint(i), 1))
	}
	const prefix = `{"featureEnabled":true,"messages":[`
	if options, err := projectWorkspaceMessages([]byte(prefix + strings.Join(rows[:maxInspectionRows], ",") + `]}`)); err != nil || len(options) != maxInspectionRows {
		t.Fatal("expected a complete snapshot at the row limit")
	}
	for _, raw := range []string{
		`{"messages":[]}`,
		`{"featureEnabled":true,"messages":null}`,
		`{"featureEnabled":true,"featureEnabled":false,"messages":[]}`,
		prefix + strings.Join(rows, ",") + `]}`,
		prefix + message + "," + message + `]}`,
		prefix + message + `,{"messageId":"two","messageType":"headline"}]}`,
		prefix + strings.Replace(message, "headline", "unexpected", 1) + `]}`,
		prefix + strings.Replace(message, "notice", strings.Repeat("é", 2048), 1) + `]}`,
		prefix + strings.Replace(message, "notice", `text\u202e`, 1) + `]}`,
		prefix + strings.Replace(message, "{", `{"archivedAt":0,"ArchivedAt":null,`, 1) + `]}`,
	} {
		if options, err := projectWorkspaceMessages([]byte(raw)); err == nil || len(options) != 0 {
			t.Fatal("accepted invalid or partial snapshot")
		}
	}
}
