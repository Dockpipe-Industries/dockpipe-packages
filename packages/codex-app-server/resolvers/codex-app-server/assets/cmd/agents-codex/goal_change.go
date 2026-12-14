package main

import (
	"bufio"
	"context"
	"encoding/json"
	"strings"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

// A goal write has a dedicated closed frame. The reviewed preview and new
// objective together can reach 7 KiB before JSON escaping.
func decodeGoalChange(line []byte) (inputMessage, error) {
	if len(line) > 48*1024 || !utf8.Valid(line) || !json.Valid(line) {
		return inputMessage{}, errRequestFields
	}
	fields, err := uniqueRequestFields(line)
	if err != nil || string(fields["v"]) != "1" || string(fields["confirm_goal"]) != "true" {
		return inputMessage{}, errRequestFields
	}
	var operation string
	var change appserversupervisor.ThreadGoalChange
	if json.Unmarshal(fields["op"], &operation) != nil || operation != "goal_change" ||
		json.Unmarshal(fields["action"], &change.Action) != nil ||
		json.Unmarshal(fields["thread"], &change.Thread) != nil ||
		json.Unmarshal(fields["expected"], &change.Expected) != nil ||
		strings.ContainsRune(change.Expected, utf8.RuneError) {
		return inputMessage{}, errRequestFields
	}

	required := 6
	if change.Action == "save_paused" {
		required++
		if json.Unmarshal(fields["objective"], &change.Objective) != nil ||
			strings.ContainsRune(change.Objective, utf8.RuneError) {
			return inputMessage{}, errRequestFields
		}
		if value, present := fields["budget_action"]; present {
			required++
			if json.Unmarshal(value, &change.BudgetAction) != nil || change.BudgetAction == "" {
				return inputMessage{}, errRequestFields
			}
			if change.BudgetAction == "set" {
				required++
				if json.Unmarshal(fields["token_budget"], &change.TokenBudget) != nil {
					return inputMessage{}, errRequestFields
				}
			}
		}
	}
	if len(fields) != required || change.Validate() != nil {
		return inputMessage{}, errRequestFields
	}
	return inputMessage{Version: 1, Operation: operation, goalChange: &change}, nil
}

func applyGoalChange(parent context.Context, scanner *bufio.Scanner, workspace, executable string,
	change appserversupervisor.ThreadGoalChange,
) outputMessage {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go readInspectionCancellation(scanner, cancel)
	err := appserversupervisor.ApplyThreadGoalChange(ctx, executable, workspace, change)
	return goalChangeResult(change, err, ctx.Err())
}

func goalChangeResult(change appserversupervisor.ThreadGoalChange, err, cancellation error) outputMessage {
	result := metadataChangeResult(change.Thread, change.Action, err, cancellation)
	switch result.Status {
	case "failure":
		result.Text = "Could not verify the thread or its goal. Refresh the goal before continuing."
	case "unknown":
		result.Text = "The goal may have changed. Refresh it before making another change."
	}
	return result
}
