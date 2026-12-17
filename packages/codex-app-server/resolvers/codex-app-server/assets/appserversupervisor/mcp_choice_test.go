package appserversupervisor

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestMCPDialectPreservesExplicitChoices(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{
		"type":"object","required":["save"],"properties":{"save":{"type":"boolean","default":true}}}}`
	for _, dialect := range []string{
		`null`, `"https://json-schema.org/draft/2020-12/schema"`,
		`"https://json-schema.org/draft/2019-09/schema"`, `"http://json-schema.org/draft-07/schema#"`,
	} {
		input := strings.Replace(request, `"type":"object"`, `"$schema":`+dialect+`,"type":"object"`, 1)
		question, _, ok := parseMCPChoice([]byte(input))
		if !ok || len(question.options) != 4 || question.summary != `Choose Server defaults (not selected): {"save":true}` {
			t.Fatalf("unexpected review for %s", dialect)
		}
		for index, expected := range []string{"decline", "cancel", `{"save":false}`, `{"save":true}`} {
			if question.options[index].answer != expected {
				t.Fatalf("dialect %s changed choice %d", dialect, index)
			}
		}
	}
	for _, declaration := range []string{
		`"$schema":""`, `"$schema":false`, `"$schema":{}`, `"$schema":"https://example.invalid/schema"`,
		`"$schema":"https://json-schema.org/draft/2020-12/schema?extra"`,
		`"$schema":null,"\u0024schema":"https://json-schema.org/draft/2020-12/schema"`,
		`"$schema":"https://json-schema.org/draft/2020-12/schema","$ref":"other"`,
	} {
		input := strings.Replace(request, `"type":"object"`, declaration+`,"type":"object"`, 1)
		if !json.Valid([]byte(input)) {
			t.Fatalf("invalid fixture: %s", declaration)
		}
		if _, _, ok := parseMCPChoice([]byte(input)); ok {
			t.Fatalf("accepted unsupported declaration: %s", declaration)
		}
	}
}

func TestMCPDefaultsAreOnlySuggestions(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{
		"type":"object","properties":{"field":{FIELD}}}}`
	for _, test := range []struct {
		schema    string
		suggested string
		display   string
	}{
		{`"type":"boolean"`, "false", "false"},
		{`"type":"integer","minimum":-1,"maximum":1`, "0.0", "0"},
		{`"type":"string","enum":["false","true"]`, `"false"`, `"false"`},
		{`"type":"array","items":{"type":"string","enum":["a","b"]}`, `[]`, `[]`},
		{`"type":"array","items":{"type":"string","enum":["a","b"]}`, `["a", "b"]`, `["a","b"]`},
	} {
		base := strings.Replace(request, "FIELD", test.schema, 1)
		original, _, ok := parseMCPChoice([]byte(base))
		if !ok {
			t.Fatal("invalid control form", base)
		}
		field := test.schema + `,"default":` + test.suggested
		form := strings.Replace(request, "FIELD", field, 1)
		question, _, ok := parseMCPChoice([]byte(form))
		if !ok || question.summary != original.summary+` Server defaults (not selected): {"field":`+test.display+"}" {
			t.Fatalf("missing typed suggestion for %s: %s", field, question.summary)
		}
		if len(original.options) != len(question.options) {
			t.Fatal("default changed the available options")
		}
		for index, option := range original.options {
			actual := question.options[index]
			if actual.answer != option.answer || actual.label != option.label {
				t.Fatalf("default changed option %d for %s", index, field)
			}
		}
	}
}

func TestMCPMultiSelectOffersWholeReviewedLists(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{"type":"object","properties":{"tags":{"type":"array","items":{"anyOf":[{"const":"z","title":"Last"},{"const":"false","title":"First"}]}}}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || !strings.Contains(question.summary, `"tags":{"false":"First","z":"Last"}`) {
		t.Fatal("expected multi-select choices with separate server labels")
	}
	expected := []string{`{}`, `{"tags":[]}`, `{"tags":["z"]}`, `{"tags":["false"]}`, `{"tags":["z","false"]}`}
	if len(question.options) != len(expected)+2 {
		t.Fatal("missing omission or selection")
	}
	for index, answer := range expected {
		option := question.options[index+2]
		if option.answer != answer || !strings.HasSuffix(option.label, answer) {
			t.Errorf("option %d does not match reviewed answer %s: %+v", index, answer, option)
		}
	}
}

func TestMCPMultiSelectLimits(t *testing.T) {
	const items = `"items":{"type":"string","enum":["a","b","c","d"]}`
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{"type":"object","required":["tags"],"properties":{"tags":{"type":"array",` + items + `,"minItems":1,"maxItems":3}}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 16 || question.options[15].answer != `{"tags":["b","c","d"]}` {
		t.Fatal("expected exactly fourteen choices plus decline and cancel")
	}
	for _, replacement := range []string{
		items, items + `,"minItems":0,"maxItems":3`, items + `,"minItems":3,"maxItems":2`,
		items + `,"minItems":5`, items + `,"maxItems":-1`, items + `,"maxItems":1.5`,
		items + `,"maxItems":1,"maxItems":2`, items + `,"minItems":1,"default":[]`,
		items + `,"maxItems":1,"default":["a","b"]`, items + `,"maxItems":2,"default":["a","a"]`,
		items + `,"maxItems":2,"default":["b","a"]`, items + `,"maxItems":2,"default":null`,
		`"items":{"enum":["a"]}`, `"items":{"type":"string","enum":["a","A"]}`,
		`"items":{"type":"string","enum":["a"],"anyOf":[]}`,
		`"items":{"anyOf":[{"const":"a","title":""}]}`,
		`"items":{"oneOf":[{"const":"a","title":"A"}]}`,
		`"items":{"type":"string","enum":["a"],"enumNames":["A"]}`,
	} {
		input := strings.Replace(request, items+`,"minItems":1,"maxItems":3`, replacement, 1)
		if !json.Valid([]byte(input)) || input == request {
			t.Fatal("invalid test input", replacement)
		}
		if _, _, ok := parseMCPChoice([]byte(input)); ok {
			t.Errorf("unexpected acceptance of %s", replacement)
		}
	}
}

func TestMCPChoiceBoundedIntegers(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{"type":"object","required":["rows"],"properties":{"rows":{"type":"integer","minimum":-1.0,"maximum":1,"title":"Rows"}}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 5 {
		t.Fatal("expected decline, cancel and all three integers")
	}
	for index, expected := range []string{"-1", "0", "1"} {
		option := question.options[index+2]
		if option.label != "Send integer: "+expected || option.answer != `{"rows":`+expected+"}" {
			t.Errorf("incorrect integer choice: %#v", option)
		}
	}
	const bounds = `"minimum":-1.0,"maximum":1`
	scientific := strings.Replace(request, bounds, `"minimum":1e1,"maximum":1.2E+1,"default":110e-1`, 1)
	question, _, ok = parseMCPChoice([]byte(scientific))
	if !ok || len(question.options) != 5 || question.options[3].answer != `{"rows":11}` {
		t.Fatal("expected exact exponential bounds and default")
	}
	for _, invalid := range []string{
		`"minimum":0`, `"maximum":1`, `"minimum":null,"maximum":2`,
		`"minimum":0,"maximum":null`, `"minimum":0,"maximum":"2"`,
		`"minimum":0,"maximum":1.00000000000000001`, `"minimum":-1.5,"maximum":2`,
		`"minimum":2,"maximum":1`, `"minimum":0,"maximum":14`,
		`"minimum":0,"minimum":1,"maximum":2`, `"minimum":0,"maximum":1,"default":2`,
		`"minimum":0,"maximum":1,"default":0.00000000000000001`, `"minimum":0,"maximum":1,"default":false`,
		`"minimum":0,"maximum":1,"enum":["0","1"]`,
		`"minimum":9007199254740991,"maximum":9007199254740992`,
		`"minimum":0,"maximum":1e99999999999`, `"minimum":1e-99999999999,"maximum":1`,
		`"minimum":0,"maximum":1,"default":100000000000000001e-17`,
		`"minimum":0,"maximum":1,"default":11e-1`,
		`"minimum":-9223372036854775808,"maximum":9223372036854775807`,
	} {
		input := strings.Replace(request, bounds, invalid, 1)
		if _, _, ok := parseMCPChoice([]byte(input)); ok {
			t.Errorf("unexpected bounds accepted: %s", invalid)
		}
	}
	for _, kind := range []string{"number", "boolean", "string"} {
		input := strings.Replace(request, "integer", kind, 1)
		if _, _, ok := parseMCPChoice([]byte(input)); ok {
			t.Errorf("integer bounds accepted for %s", kind)
		}
	}
}

func TestMCPIntegerCombinationLimit(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{"type":"object","required":["rows","compact"],"properties":{"compact":{"type":"boolean"},"rows":{"type":"integer","minimum":0,"maximum":6.0}}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 16 {
		t.Fatal("expected fourteen answers plus decline and cancel")
	}
	if question.options[0].answer != "decline" || question.options[1].answer != "cancel" ||
		question.options[2].answer != `{"compact":false,"rows":0}` ||
		question.options[15].answer != `{"compact":true,"rows":6}` {
		t.Fatal("wrong control actions or integer range endpoints")
	}
	oversized := strings.Replace(request, "6.0", "7.0", 1)
	if _, _, ok := parseMCPChoice([]byte(oversized)); ok {
		t.Fatal("accepted more than fourteen answers")
	}
}

func TestMCPOptionalAnswerLimitIncludesOmission(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{
		"type":"object","properties":{"rows":{"type":"integer","minimum":0,"maximum":12}}
	}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 16 || question.options[2].answer != "{}" ||
		question.options[3].label != `Send: {"rows":0}` || question.options[15].answer != `{"rows":12}` {
		t.Fatalf("omission and all thirteen values must be offered: %+v", question)
	}
	oversized := strings.Replace(request, "12", "13", 1)
	if _, _, ok := parseMCPChoice([]byte(oversized)); ok {
		t.Fatal("accepted fifteen answers including omission")
	}
}

func TestMCPOptionalFieldsOfferExactSubsets(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","message":"Choose","requestedSchema":{
		"type":"object","required":["format"],"properties":{
			"rows":{"type":"integer","minimum":0,"maximum":0},
			"format":{"type":"string","enum":["plain"]},
			"compact":{"type":"boolean"}
		}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || question.id != "format, compact (optional), rows (optional)" || len(question.options) != 8 {
		t.Fatalf("missing optional choices: %+v", question)
	}
	for index, content := range []string{
		`{"format":"plain"}`, `{"format":"plain","rows":0}`,
		`{"compact":false,"format":"plain"}`, `{"compact":false,"format":"plain","rows":0}`,
		`{"compact":true,"format":"plain"}`, `{"compact":true,"format":"plain","rows":0}`,
	} {
		option := question.options[index+2]
		if option.answer != content || option.label != "Send: "+content {
			t.Errorf("choice %d did not show the exact answer: %+v", index, option)
		}
	}
	for _, replacement := range []string{`"required":[],`, `"required":null,`, ""} {
		optional := strings.Replace(request, `"required":["format"],`, replacement, 1)
		question, _, ok := parseMCPChoice([]byte(optional))
		if !ok || len(question.options) != 14 || question.options[2].answer != "{}" ||
			question.options[2].label != "Accept with no fields: {}" {
			t.Errorf("missing explicit empty answer for %s", replacement)
		}
	}
	for _, invalid := range []string{
		strings.Replace(request, `"maximum":0`, `"maximum":3`, 1),
		strings.Replace(request, `"compact":`, `"FORMAT":`, 1),
		strings.Replace(request, `"compact":`, `"compact":{},"compact":`, 1),
		strings.Replace(request, `"boolean"`, `"boolean","default":"true"`, 1),
		strings.Replace(request, `"required":["format"]`, `"required":["missing"]`, 1),
	} {
		if _, _, ok := parseMCPChoice([]byte(invalid)); ok {
			t.Errorf("accepted invalid or oversized optional form: %s", invalid)
		}
	}
}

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
		{`"required":["name"]`, `"required":["name","name"]`},
		{`"properties":{"name":`, `"properties":{"token":{},"name":`},
		{`"type":"string"`, `"type":"string","default":"PLAIN"`},
		{`"type":"string"`, `"type":"string","default":"plain","default":"rich"`},
		{`"type":"string"`, `"type":"number"`},
		{`"type":"string"`, `"type":"boolean"`},
		{`"type":"string","enum":["plain","rich"]`, `"type":"boolean","enum":null`},
		{`"type":"string","enum":["plain","rich"]`, `"type":"boolean","default":null`},
		{`"type":"string","enum":["plain","rich"]`, `"type":"boolean","type":"boolean"`},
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

func TestMCPTitledChoicesKeepLabelsSeparateFromValues(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","threadId":"thread","turnId":"turn","message":"Choose","requestedSchema":{"type":"object","required":["format","compact"],"properties":{"format":{"type":"string","oneOf":[{"const":"plain","title":"Plain text"},{"const":"cancel","title":"Résumé"}]},"compact":{"type":"boolean"}}}}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 6 {
		t.Fatal("expected four choices plus decline and cancel")
	}
	option := question.options[4]
	if option.answer != `{"compact":false,"format":"cancel"}` || option.label != "Send: "+option.answer ||
		!strings.Contains(question.summary, `Server labels by field and value: {"format":{"cancel":"Résumé","plain":"Plain text"}}`) {
		t.Fatalf("unexpected choice: %+v", option)
	}
	for _, invalid := range []string{
		strings.Replace(request, `"oneOf":`, `"enum":[],"oneOf":`, 1),
		strings.Replace(request, `"const":"cancel"`, `"const":"PLAIN"`, 1),
		strings.Replace(request, `"const":"cancel"`, `"const":false`, 1),
		strings.Replace(request, `"title":"Résumé"`, `"title":null`, 1),
		strings.Replace(request, `"title":"Résumé"`, `"title":"A","title":"B"`, 1),
		strings.Replace(request, `"title":"Résumé"`, `"title":"A","extra":1`, 1),
		strings.Replace(request, "Résumé", `Title\u202e`, 1),
		strings.Replace(request, "Résumé", strings.Repeat("é", 65), 1),
	} {
		if _, _, ok := parseMCPChoice([]byte(invalid)); ok {
			t.Fatalf("accepted ambiguous or unsupported choice %s", invalid)
		}
	}
}

func TestMCPLegacyLabelsFollowEnumOrderAndStayOutOfAnswers(t *testing.T) {
	const request = `{
		"mode":"form","serverName":"local","threadId":"thread","turnId":"turn","message":"Choose",
		"requestedSchema":{"type":"object","required":["format","compact"],"properties":{
			"format":{"type":"string","enum":["z","a"],"enumNames":["Résumé","Plain text"],"title":"File format"},
			"compact":{"type":"boolean","description":"Hide blank rows"}
		}}
	}`
	question, _, ok := parseMCPChoice([]byte(request))
	if !ok || len(question.options) != 6 {
		t.Fatal("expected all four answers plus decline and cancel")
	}
	if !strings.Contains(question.summary, `{"format":{"a":"Plain text","z":"Résumé"}}`) ||
		!strings.Contains(question.summary, `{"compact":{"description":"Hide blank rows"},"format":{"title":"File format"}}`) {
		t.Fatalf("missing or reversed server labels: %s", question.summary)
	}
	if question.options[2].answer != `{"compact":false,"format":"z"}` ||
		question.options[5].answer != `{"compact":true,"format":"a"}` {
		t.Fatal("field metadata changed an answer")
	}
	_, _, _, pending, _ := startUserInputRequest(t)
	if _, _, ok := projectProviderUserInput([]providerUserInputQuestion{question}, pending); !ok {
		t.Fatal("the complete question should fit")
	}
	// Each label is valid individually. Their combined display must still fit.
	expanded := request
	for _, label := range []string{"Résumé", "Plain text", "File format", "Hide blank rows"} {
		expanded = strings.Replace(expanded, label, strings.Repeat("é", 64), 1)
	}
	oversized, _, ok := parseMCPChoice([]byte(expanded))
	if !ok || len(oversized.summary) <= 512 {
		t.Fatal("expected valid fields with an oversized summary")
	}
	if _, _, ok := projectProviderUserInput([]providerUserInputQuestion{oversized}, pending); ok {
		t.Fatal("a partial or oversized question reached review")
	}
	for _, invalid := range []string{
		strings.Replace(request, `["Résumé","Plain text"]`, `["Résumé"]`, 1),
		strings.Replace(request, `["Résumé","Plain text"]`, `["A","B","C"]`, 1),
		strings.Replace(request, `"Résumé"`, `null`, 1),
		strings.Replace(request, `"Résumé"`, `"label\u202e"`, 1),
		strings.Replace(request, `"title":"File format"`, `"title":"A","title":"B"`, 1),
		strings.Replace(request, `"File format"`, `" File format"`, 1),
		strings.Replace(request, `"Hide blank rows"`, `false`, 1),
		strings.Replace(request, "Hide blank rows", strings.Repeat("é", 65), 1),
		strings.Replace(request, `"description":`, `"default":0,"description":`, 1),
		strings.Replace(request, `"enumNames":`, `"oneOf":[],"enumNames":`, 1),
		strings.Replace(request, `"enum":["z","a"]`, `"oneOf":[{"const":"z","title":"Z"}]`, 1),
	} {
		if !json.Valid([]byte(invalid)) || invalid == request {
			t.Fatal("bad label fixture")
		}
		if _, _, ok := parseMCPChoice([]byte(invalid)); ok {
			t.Fatalf("accepted invalid labels: %s", invalid)
		}
	}
}

func TestMCPChoiceRejectsPartialOrAmbiguousCombinations(t *testing.T) {
	const request = `{"mode":"form","serverName":"local","threadId":"thread","turnId":"turn","message":"Choose","requestedSchema":{"type":"object","required":["name","flag"],"properties":{"name":{"type":"string","enum":["plain","rich"]},"flag":{"type":"boolean"}}}}`
	longField := strings.ReplaceAll(request, "name", strings.Repeat("n", 64))
	for _, invalid := range []string{
		strings.Replace(request, `"name","flag"`, `"name","name"`, 1),
		strings.ReplaceAll(request, `"flag"`, `"NAME"`),
		strings.Replace(request, `"name","flag"`, `"name","missing"`, 1),
		strings.Replace(request, `"boolean"`, `"boolean","default":{}`, 1),
		strings.Replace(request, `"plain","rich"`, `"a","b","c","d","e","f","g","h"`, 1),
		strings.Replace(longField, "rich", strings.Repeat("r", 64), 1),
	} {
		if !json.Valid([]byte(invalid)) || invalid == request {
			t.Fatal("bad combination fixture")
		}
		if _, _, ok := parseMCPChoice([]byte(invalid)); ok {
			t.Fatalf("accepted invalid form %s", invalid)
		}
	}
	bounded := strings.Replace(request, `"plain","rich"`, `"a","b","c","d","e","f","g"`, 1)
	question, _, ok := parseMCPChoice([]byte(bounded))
	if !ok || len(question.options) != 16 {
		t.Fatal("expected fourteen complete choices and two actions")
	}
}
