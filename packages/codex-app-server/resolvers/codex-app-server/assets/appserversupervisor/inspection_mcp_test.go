package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestMCPResourceSnapshotRejectsPartialOrUnsafeResults(t *testing.T) {
	const format = `{"data":[{"name":"example","authStatus":"oAuth","tools":{},"resources":[%s],"resourceTemplates":[{"name":"Chapter","uriTemplate":"file:///{id}"}]}]}`
	const row = `{"name":"Book","uri":"file:///private"}`
	page := strings.Repeat(row+",", maxInspectionRows-2) + row
	options, err := projectMCPInventory(json.RawMessage(fmt.Sprintf(format, page)), true)
	if err != nil || len(options) != maxInspectionRows || options[0].ID == options[1].ID {
		t.Fatalf("unexpected full snapshot: %v %v", options, err)
	}
	for _, malformed := range []string{
		page + "," + row,
		`{"name":"Book"}`,
		`{"name":"Book","uri":null}`,
		`{"name":"Book","name":"Other","uri":"x"}`,
		`{"name":"  ","uri":"x"}`,
		`{"name":"a\u202eb","uri":"x"}`,
		`{"name":"a\nb","uri":"x"}`,
		`{"name":"` + strings.Repeat("é", 65) + `","uri":"x"}`,
	} {
		options, err := projectMCPInventory(json.RawMessage(fmt.Sprintf(format, malformed)), true)
		if err == nil || options != nil {
			t.Fatalf("accepted malformed or incomplete resource list: %v", options)
		}
	}
}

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
