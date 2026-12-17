package main

import (
	"context"
	"errors"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func TestGoalChangeRequiresReviewedFrame(t *testing.T) {
	const create = `{"v":1,"op":"goal_change","action":"save_paused","thread":"selected","expected":"","objective":"Fruit notes","budget_action":"set","token_budget":800,"confirm_goal":true}`
	request, _, err := decodeInitialFrame([]byte(create))
	if err != nil || request.goalChange == nil {
		t.Fatalf("valid creation rejected: %v", err)
	}
	want := appserversupervisor.ThreadGoalChange{
		Action: "save_paused", Thread: "selected", Objective: "Fruit notes", BudgetAction: "set", TokenBudget: 800,
	}
	if *request.goalChange != want {
		t.Fatalf("unexpected change: %+v", request.goalChange)
	}
	for _, change := range [][2]string{
		{`"confirm_goal":true`, `"confirm_goal":false`},
		{`"confirm_goal":true`, `"confirm_goal":"true"`},
		{`"confirm_goal":true`, `"confirm_goal":true,"confirm_goal":true`},
		{`"confirm_goal":true`, `"prompt":"secret"`},
		{`"expected":"",`, ""},
		{`"thread"`, `"THREAD"`},
		{`"selected"`, `"one","thread":"two"`},
		{`"goal_change"`, `"start"`},
		{`"save_paused"`, `"active"`},
		{`"save_paused"`, `"clear"`},
		{`"budget_action":"set",`, ""},
		{`"token_budget":800,`, ""},
		{"800", "0"},
		{"800", "null"},
		{"800", "1.5"},
		{"800", "9007199254740992"},
		{"Fruit notes", `\ud800`},
		{"Fruit notes", strings.Repeat("x", 3073)},
		{"}", "}{}"},
	} {
		invalid := strings.Replace(create, change[0], change[1], 1)
		if _, _, err := decodeInitialFrame([]byte(invalid)); err == nil {
			t.Errorf("accepted invalid mutation %q", change[0])
		}
	}
}

func TestGoalChangeSeparatesStatusFromBudget(t *testing.T) {
	const prefix = `{"v":1,"op":"goal_change","thread":"selected","expected":"reviewed","confirm_goal":true,`
	if _, _, err := decodeInitialFrame([]byte(prefix + `"action":"clear"}`)); err == nil {
		t.Fatal("accepted unconditional goal deletion")
	}
	for _, action := range []string{"pause", "complete"} {
		line := prefix + `"action":"` + action + `"`
		request, _, err := decodeInitialFrame([]byte(line + "}"))
		if err != nil || request.goalChange == nil || request.goalChange.Action != action {
			t.Fatalf("rejected %s", action)
		}
		for _, extra := range []string{`,"objective":""`, `,"token_budget":0`, `,"budget_action":"remove"`} {
			if _, _, err := decodeInitialFrame([]byte(line + extra + "}")); err == nil {
				t.Fatalf("%s accepted %s", action, extra)
			}
		}
	}
	for _, option := range []string{"", `,"budget_action":"remove"`} {
		line := prefix + `"action":"save_paused","objective":"Notes"` + option + "}"
		request, _, err := decodeInitialFrame([]byte(line))
		if err != nil || request.goalChange == nil || (request.goalChange.BudgetAction == "remove") != (option != "") {
			t.Fatalf("confused removal and retention for %q", option)
		}
	}
}

func TestGoalChangeOutcomeDoesNotEchoObjective(t *testing.T) {
	change := appserversupervisor.ThreadGoalChange{Action: "save_paused", Thread: "selected", Objective: "private"}
	confirmed := errors.Join(appserversupervisor.ErrThreadActionConfirmed, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	result := goalChangeResult(change, confirmed, context.Canceled)
	if result.Status != "success" || result.Thread != change.Thread || result.ID != change.Action || result.Text != "" || !result.unconfirmedShutdown {
		t.Fatalf("lost goal receipt: %+v", result)
	}
	unknown := errors.Join(context.Canceled, appserversupervisor.ErrThreadActionUnconfirmed)
	if result := goalChangeResult(change, unknown, context.Canceled); result.Status != "unknown" || strings.Contains(result.Text, "private") {
		t.Fatalf("lost goal uncertainty: %+v", result)
	}
}
