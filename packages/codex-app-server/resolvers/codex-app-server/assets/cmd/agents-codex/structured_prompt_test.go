package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestSchemaOnlyForReadOnlyEphemeralPrompt(t *testing.T) {
	t.Setenv("DOCKPIPE_AGENTS_PROMPT_ONLY", "1")
	t.Setenv("DOCKPIPE_REVIEW_EPHEMERAL", "1")
	schema := `{"type":"object","additionalProperties":false,"properties":{},"required":[]}`
	makeRequest := func(value string) string {
		encoded, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}

		return `{"v":1,"op":"start","prompt":"check","read_only":true,"reasoning":"medium","output_schema":` + string(encoded) + "}"
	}
	valid := makeRequest(schema)
	message, err := decodeMessage([]byte(valid))
	if err != nil || message.schema != schema {
		t.Fatal("valid schema did not survive decoding")
	}

	for _, invalid := range []string{
		makeRequest("[]"),
		makeRequest("{"),
		makeRequest(`{"type":"object","additionalProperties":true}`),
		makeRequest(schema + strings.Repeat(" ", 12288)),
		strings.Replace(valid, "start", "steer", 1),
		strings.Replace(valid, "true", "false", 1),
		strings.Replace(valid, "output_schema", "OUTPUT_SCHEMA", 1),
		strings.Replace(valid, `"op"`, `"thread":"existing","op"`, 1),
		strings.Replace(valid, `"op"`, `"output_schema":"{}","op"`, 1),
	} {
		if _, err := decodeMessage([]byte(invalid)); err == nil {
			t.Fatal("invalid or mixed schema request accepted")
		}
	}

	for _, name := range []string{"DOCKPIPE_AGENTS_PROMPT_ONLY", "DOCKPIPE_REVIEW_EPHEMERAL"} {
		t.Setenv(name, "0")
		if _, err := decodeMessage([]byte(valid)); err == nil {
			t.Fatalf("schema accepted without %s", name)
		}

		t.Setenv(name, "1")
	}
}
