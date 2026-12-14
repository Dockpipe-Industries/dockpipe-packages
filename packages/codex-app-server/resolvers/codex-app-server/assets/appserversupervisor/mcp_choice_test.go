package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestMCPChoiceRejectsAmbiguousAndUnsupportedForms(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","threadId":"thread","turnId":"turn","message":"Choose","requestedSchema":{"type":"object","required":["name"],"properties":{"name":{"type":"string","enum":["plain","rich"]}}}}`
	if _, server, ok := parseMCPChoice(json.RawMessage(request)); !ok || server != "local" {
		t.Fatal("valid enum was rejected")
	}
	for _, test := range []struct{ key, replacement string }{
		{`"mode":"form"`, `"mode":"url"`},
		{`"mode":"form"`, `"mode":"openai/form"`},
		{`"mode":"form"`, `"_meta":{"approval":true},"mode":"form"`},
		{`"serverName":"local"`, `"serverName":"local","serverName":"other"`},
		{`"serverName":"local"`, `"serverName":"local\\nagent"`},
		{`"message":"Choose"`, `"message":"test\u202e"`},
		{`"required":["name"]`, `"required":["other"]`},
		{`"required":["name"]`, `"required":[]`},
		{`"properties":{"name":`, `"properties":{"token":{},"name":`},
		{`"type":"string"`, `"type":"string","default":"plain"`},
		{`"type":"string"`, `"type":"number"`},
		{`"enum":["plain","rich"]`, `"enum":["plain","PLAIN"]`},
		{`"enum":["plain","rich"]`, `"enum":[]`},
		{`"enum":["plain","rich"]`, `"enum":["label with spaces"]`},
	} {
		input := strings.Replace(request, test.key, test.replacement, 1)
		if !json.Valid([]byte(input)) || input == request {
			t.Fatalf("bad fixture %s", test.replacement)
		}
		if _, _, ok := parseMCPChoice(json.RawMessage(input)); ok {
			t.Errorf("accepted %s", test.replacement)
		}
	}
}
