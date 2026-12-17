package appserversupervisor

import (
	"encoding/json"
	"regexp"
	"strings"

	"dockpipe.packages/codex-app-server/providersession"
)

const mcpChoiceRequest = "mcpServer/elicitation/request"

var mcpChoiceName = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$`)

// Elicitations carry no item ID. Only bind them to a single, named, active
// tool call. Keep unrelated tool events usable if their metadata is absent.
func mcpChoiceOrigin(raw json.RawMessage) (string, string) {
	var event struct {
		Item json.RawMessage `json:"item"`
	}
	var tool struct {
		Server string `json:"server"`
		Tool   string `json:"tool"`
	}
	if !uniqueJSONObjectKeys(raw, "item", "threadId", "turnId") || json.Unmarshal(raw, &event) != nil ||
		!uniqueJSONObjectKeys(event.Item, "server", "tool", "id", "type") || json.Unmarshal(event.Item, &tool) != nil ||
		!mcpChoiceName.MatchString(tool.Server) || !mcpChoiceName.MatchString(tool.Tool) {
		return "", ""
	}
	return tool.Server, tool.Tool
}

// Only a single required string enum can be represented without hiding
// defaults, constraints, other fields or the meaning of the selected value.
func parseMCPChoice(raw json.RawMessage) (providerUserInputQuestion, string, bool) {
	var request struct {
		Mode    string          `json:"mode"`
		Server  string          `json:"serverName"`
		Message string          `json:"message"`
		Schema  json.RawMessage `json:"requestedSchema"`
	}
	fields, ok := objectFields(raw, "threadId", "turnId", "serverName", "mode", "message", "requestedSchema", "_meta")
	if !ok || presentJSON(fields["_meta"]) || json.Unmarshal(raw, &request) != nil ||
		request.Mode != "form" || !mcpChoiceName.MatchString(request.Server) {
		return providerUserInputQuestion{}, "", false
	}
	message, ok := userInputDisplayMetadata(request.Message, 200, true)
	if !ok || message == "" || message != request.Message {
		return providerUserInputQuestion{}, "", false
	}
	var schema struct {
		Type       string          `json:"type"`
		Properties json.RawMessage `json:"properties"`
		Required   []string        `json:"required"`
	}
	if _, ok := objectFields(request.Schema, "type", "properties", "required"); !ok ||
		json.Unmarshal(request.Schema, &schema) != nil || schema.Type != "object" || len(schema.Required) != 1 {
		return providerUserInputQuestion{}, "", false
	}
	name := schema.Required[0]
	properties, ok := objectFields(schema.Properties, name)
	if !ok || !mcpChoiceName.MatchString(name) {
		return providerUserInputQuestion{}, "", false
	}
	var choice struct {
		Type   string   `json:"type"`
		Values []string `json:"enum"`
	}
	if _, ok := objectFields(properties[name], "type", "enum"); !ok ||
		json.Unmarshal(properties[name], &choice) != nil || choice.Type != "string" ||
		len(choice.Values) == 0 || len(choice.Values) > 14 {
		return providerUserInputQuestion{}, "", false
	}
	question := providerUserInputQuestion{id: name, summary: message}
	question.options = []providerUserInputOption{
		{label: "Decline request", answer: "decline"},
		{label: "Cancel request", answer: "cancel"},
	}
	seen := make(map[string]bool)
	for _, value := range choice.Values {
		key := strings.ToLower(value)
		if !mcpChoiceName.MatchString(value) || seen[key] {
			return providerUserInputQuestion{}, "", false
		}
		seen[key] = true
		question.options = append(question.options, providerUserInputOption{
			label: "Send value: " + value, answer: "accept:" + value,
		})
	}
	return question, request.Server, true
}

func mcpChoiceResult(response providersession.UserInputResponse, question pendingUserInputQuestion) (map[string]any, bool) {
	if len(response.SelectedOptionRefs) != 1 || response.Text != "" || len(response.Additional) != 0 {
		return nil, false
	}
	action := question.answerByOption[response.SelectedOptionRefs[0]]
	if action == "decline" || action == "cancel" {
		return map[string]any{"action": action}, true
	}
	value, ok := strings.CutPrefix(action, "accept:")
	if !ok || !mcpChoiceName.MatchString(value) {
		return nil, false
	}
	return map[string]any{"action": "accept", "content": map[string]string{question.questionID: value}}, true
}
