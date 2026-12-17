package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

var settingIdentifier = regexp.MustCompile(`^setting-[0-9a-f]{64}$`)

// A settings change cannot share a frame with a prompt or inspection.
// Only the resolver can translate a reviewed row into a native path.
func decodeSkillSetting(line []byte) (inputMessage, error) {
	if len(line) > 4096 || !utf8.Valid(line) || !json.Valid(line) {
		return inputMessage{}, errRequestFields
	}
	fields, err := uniqueRequestFields(line)
	if err != nil || len(fields) != 6 || string(fields["v"]) != "1" || string(fields["confirm_profile"]) != "true" {
		return inputMessage{}, errRequestFields
	}
	var operation string
	var setting appserversupervisor.SkillSettingRequest
	if json.Unmarshal(fields["op"], &operation) != nil || operation != "skill_setting" ||
		json.Unmarshal(fields["enabled"], &setting.Enable) != nil ||
		json.Unmarshal(fields["id"], &setting.Expected.ID) != nil || !settingIdentifier.MatchString(setting.Expected.ID) ||
		json.Unmarshal(fields["expected"], &setting.Expected.Text) != nil {
		return inputMessage{}, errRequestFields
	}
	previous := "Enabled"
	if setting.Enable {
		previous = "Disabled"
	}
	label := setting.Expected.Text
	if len(label) > 512 || strings.IndexFunc(label, unicode.IsControl) >= 0 ||
		(!strings.HasSuffix(label, " · user · "+previous) && !strings.HasSuffix(label, " · repo · "+previous)) {
		return inputMessage{}, errRequestFields
	}
	return inputMessage{Version: 1, Operation: operation, skillSetting: &setting}, nil
}

func applySkillSetting(parent context.Context, input *bufio.Scanner, workspace, executable string,
	request appserversupervisor.SkillSettingRequest,
) outputMessage {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go readInspectionCancellation(input, cancel)
	err := appserversupervisor.ApplySkillSetting(ctx, executable, workspace, request)
	return skillSettingResult(request, err, ctx.Err())
}

func skillSettingResult(request appserversupervisor.SkillSettingRequest, err, cancellation error) outputMessage {
	var result outputMessage
	switch {
	case err == nil || errors.Is(err, appserversupervisor.ErrSkillSettingConfirmed):
		state := "disabled"
		if request.Enable {
			state = "enabled"
		}
		result = outputMessage{Type: "done", Status: "success", ID: request.Expected.ID, Text: state}
	case errors.Is(err, appserversupervisor.ErrSkillSettingUnconfirmed):
		result = terminal("unknown", "The profile may have changed. Refresh skills before making another change.")
	case cancellation != nil:
		result = terminal("cancelled", "")
	default:
		result = terminal("failure", "Could not verify the selected skill. Refresh skills before continuing.")
	}
	result.unconfirmedShutdown = errors.Is(err, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	return result
}
