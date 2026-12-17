package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestMCPStatusRequiresCompleteBoundedSnapshot(t *testing.T) {
	const row = `{"name":"fixture","authStatus":"oAuth","tools":{},"resources":[],"resourceTemplates":[]}`
	options, err := projectMCPStatus(json.RawMessage(`{"data":[` + row + `],"nextCursor":null}`))
	if err != nil || len(options) != 1 || options[0].Text != "fixture · OAuth · Tools: 0" {
		t.Fatalf("unexpected status: %v %v", options, err)
	}
	var servers []string
	for index := 0; index <= maxInspectionRows; index++ {
		servers = append(servers, strings.Replace(row, "fixture", fmt.Sprintf("fixture-%d", index), 1))
	}
	for _, malformed := range []string{
		`{"data":null}`,
		`{"data":[],"nextCursor":"more"}`,
		`{"data":[` + strings.Join(servers, ",") + `]}`,
		`{"data":[` + row + "," + row + `]}`,
		`{"data":[` + strings.Replace(row, "fixture", "bad name", 1) + `]}`,
		`{"data":[` + strings.Replace(row, "oAuth", "unknown", 1) + `]}`,
		`{"data":[` + strings.Replace(row, "{}", "null", 1) + `]}`,
		`{"data":[` + strings.Replace(row, "{}", `{"tool":{},"tool":{}}`, 1) + `]}`,
	} {
		if result, err := projectMCPStatus(json.RawMessage(malformed)); err == nil || len(result) != 0 {
			t.Fatal("malformed or partial inventory was displayed")
		}
	}
}
