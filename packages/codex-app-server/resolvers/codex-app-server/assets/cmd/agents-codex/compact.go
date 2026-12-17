package main

import (
	"encoding/json"
	"unicode/utf8"
)

// Compaction can submit prior conversation context to the provider. Keep
// confirmation separate from prompts, fork targets and interactive controls.
func decodeCompaction(line []byte) (inputMessage, error) {
	if len(line) > 24*1024 || !utf8.Valid(line) || !json.Valid(line) {
		return inputMessage{}, errRequestFields
	}
	fields, err := uniqueRequestFields(line)
	if err != nil || string(fields["v"]) != "1" || string(fields["confirm_provider"]) != "true" {
		return inputMessage{}, errRequestFields
	}
	for name := range fields {
		switch name {
		case "op", "v", "thread", "state_dir", "confirm_provider", "read_only", "model", "reasoning":
		default:
			return inputMessage{}, errRequestFields
		}
	}
	request := inputMessage{Version: 1}
	if json.Unmarshal(fields["op"], &request.Operation) != nil || request.Operation != "compact" ||
		json.Unmarshal(fields["thread"], &request.Thread) != nil || !identifier.MatchString(request.Thread) ||
		json.Unmarshal(fields["state_dir"], &request.StateDir) != nil || request.StateDir == "" ||
		json.Unmarshal(fields["read_only"], &request.ReadOnly) != nil {
		return inputMessage{}, errRequestFields
	}
	for name, destination := range map[string]*string{"model": &request.Model, "reasoning": &request.Reasoning} {
		if value, present := fields[name]; present {
			if json.Unmarshal(value, destination) != nil || !identifier.MatchString(*destination) {
				return inputMessage{}, errRequestFields
			}
		}
	}
	return request, nil
}
