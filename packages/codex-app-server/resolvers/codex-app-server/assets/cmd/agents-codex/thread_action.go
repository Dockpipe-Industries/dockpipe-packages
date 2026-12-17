package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const maxThreadActionBytes = 24 * 1024

func decodeInitialFrame(line []byte) (inputMessage, appserversupervisor.ThreadActionRequest, error) {
	var header struct {
		Operation string `json:"op"`
	}
	var action appserversupervisor.ThreadActionRequest
	if err := json.Unmarshal(line, &header); err != nil {
		return inputMessage{}, action, errRequestFields
	}
	switch header.Operation {
	case "goal_change":
		request, err := decodeGoalChange(line)
		return request, action, err
	case "compact":
		request, err := decodeCompaction(line)
		return request, action, err
	case "skill_setting":
		request, err := decodeSkillSetting(line)
		return request, action, err
	case "recover_fork":
		request, err := decodeForkRecovery(line)
		return request, action, err
	case "thread_action":
		validated, ok := decodeThreadAction(line)
		if !ok {
			return inputMessage{}, action, errors.New("invalid thread action")
		}
		return inputMessage{Version: 1, Operation: header.Operation}, validated, nil
	}

	request, err := decodeMessage(line)
	if err != nil || request.Version != 1 {
		return inputMessage{}, action, errors.New("invalid initial frame")
	}
	switch request.Operation {
	case "compact", "goal_change", "thread_action", "skill_setting":
		return inputMessage{}, action, errors.New("invalid initial frame")
	}
	return request, action, nil
}

// A reviewed change has a separate, closed wire format. In particular it
// cannot inherit a turn prompt, a continuation directory or an inspect section.
func decodeThreadAction(line []byte) (appserversupervisor.ThreadActionRequest, bool) {
	var empty appserversupervisor.ThreadActionRequest
	// The largest field is a 2048-byte cursor, even fully escaped.
	if len(line) > maxThreadActionBytes || !utf8.Valid(line) || !json.Valid(line) {
		return empty, false
	}
	decoder := json.NewDecoder(bytes.NewReader(line))
	decoder.UseNumber()
	token, err := decoder.Token()
	if err != nil || token != json.Delim('{') {
		return empty, false
	}
	var request appserversupervisor.ThreadActionRequest
	fields := map[string]*string{
		"action":   &request.Action,
		"thread":   &request.Thread,
		"expected": &request.Expected,
		"name":     &request.Name,
		"search":   &request.Search,
		"cursor":   &request.Cursor,
	}
	seen := make(map[string]bool)
	for decoder.More() {
		key, err := decoder.Token()
		name, ok := key.(string)
		if err != nil || !ok || seen[name] {
			return empty, false
		}
		seen[name] = true
		value, err := decoder.Token()
		if err != nil {
			return empty, false
		}
		switch name {
		case "v":
			if value != json.Number("1") {
				return empty, false
			}
		case "include_descendants":
			if value != true {
				return empty, false
			}
			request.IncludeDescendants = true
		case "op":
			if value != "thread_action" {
				return empty, false
			}
		default:
			field, known := fields[name]
			text, valid := value.(string)
			if !known || !valid || (name == "cursor" && text == "") {
				return empty, false
			}
			*field = text
		}
	}
	if !seen["v"] || !seen["op"] || seen["name"] != (request.Action == "rename") || request.Validate() != nil {
		return empty, false
	}
	return request, true
}

func applyThreadAction(parent context.Context, input *bufio.Scanner, workspace, executable string,
	request appserversupervisor.ThreadActionRequest,
) outputMessage {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go readInspectionCancellation(input, cancel)
	err := appserversupervisor.ApplyThreadAction(ctx, executable, workspace, request)
	return threadActionResult(request, err, ctx.Err())
}

func threadActionResult(request appserversupervisor.ThreadActionRequest, err, cancellation error) outputMessage {
	return metadataChangeResult(request.Thread, request.Action, err, cancellation)
}

func metadataChangeResult(thread, action string, err, cancellation error) outputMessage {
	var result outputMessage
	switch {
	case err == nil || errors.Is(err, appserversupervisor.ErrThreadActionConfirmed):
		result = outputMessage{Type: "done", Status: "success", Thread: thread, ID: action}
	case errors.Is(err, appserversupervisor.ErrThreadActionUnconfirmed):
		result = terminal("unknown", "The provider change could not be confirmed. Refresh provider threads before continuing.")
	case cancellation != nil:
		result = terminal("cancelled", "")
	default:
		result = terminal("failure", "Could not verify this provider thread. Refresh provider threads before continuing.")
	}
	result.unconfirmedShutdown = errors.Is(err, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	return result
}
