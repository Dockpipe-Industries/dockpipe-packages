package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
)

const (
	noGoalReply = `{"goal":null}`
	pausedGoal  = `{"threadId":"native-thread","status":"paused","objective":"Fruit notes","tokensUsed":0,"tokenBudget":800,"timeUsedSeconds":0,"createdAt":5,"updatedAt":5}`
	pausedReply = `{"goal":` + pausedGoal + `}`
)

func TestGoalChangeRequiresExplicitScope(t *testing.T) {
	for _, request := range []ThreadGoalChange{
		{Action: "clear", Thread: "native-thread"},
		{Action: "active", Thread: "native-thread", Expected: "reviewed"},
		{Action: "complete", Thread: "native-thread", Expected: "reviewed", Objective: "unexpected"},
		{Action: "pause", Thread: "native-thread", Expected: "reviewed", BudgetAction: "remove"},
		{Action: "save_paused", Thread: "native-thread", Objective: " "},
		{Action: "save_paused", Thread: "native-thread", Objective: "Notes", BudgetAction: "set"},
		{Action: "save_paused", Thread: "native-thread", Objective: "Notes", TokenBudget: 10},
		{Action: "save_paused", Thread: "native-thread", Objective: "Notes", BudgetAction: "remove"},
		{Action: "save_paused", Thread: "native-thread", Objective: "Notes\u202e"},
	} {
		if request.Validate() == nil {
			t.Errorf("accepted invalid %s request", request.Action)
		}
	}
}

func goalChangeFixture(t *testing.T, workspace string, request ThreadGoalChange) (*fakeChild, *bufio.Scanner, <-chan error) {
	t.Helper()
	child := newFakeChild()
	scanner, done, _ := startMetadataFixture(t, child, exitOnCloseChild{child}, func(ctx context.Context, launcher Launcher) error {
		return applyThreadGoalChange(ctx, launcher, workspace, request)
	})
	return child, scanner, done
}

func goalReadFixture(t *testing.T, child *fakeChild, scanner *bufio.Scanner, id uint64, method, reply string) {
	t.Helper()
	want := map[string]any{"threadId": "native-thread"}
	if method == "thread/read" {
		want["includeTurns"] = false
	}
	if params := threadActionFixtureParams(t, scanner, method, id); !reflect.DeepEqual(params, want) {
		t.Fatalf("unexpected %s params %+v", method, params)
	}
	writeThreadActionResponse(t, child, id, reply)
}

func reviewedGoalFixture(t *testing.T) string {
	t.Helper()
	rows, err := projectThreadGoal(json.RawMessage(pausedReply), "native-thread")
	if err != nil || len(rows) != 1 {
		t.Fatal("invalid fixture")
	}
	return rows[0].Text
}

func TestGoalChangeVerifiesNativeWriteAndReadback(t *testing.T) {
	for _, action := range []string{"create", "edit", "remove budget", "complete", "clear", "stale", "mismatched notice", "changed after write", "active thread"} {
		t.Run(action, func(t *testing.T) {
			workspace := t.TempDir()
			request := ThreadGoalChange{Thread: "native-thread", Expected: reviewedGoalFixture(t), Action: "save_paused", Objective: "Citrus notes"}
			before := pausedReply
			after := strings.Replace(pausedReply, "Fruit", "Citrus", 1)
			method := "thread/goal/set"
			params := map[string]any{"threadId": request.Thread, "objective": request.Objective, "status": "paused"}
			switch action {
			case "create":
				request.Expected = ""
				request.BudgetAction = "set"
				request.TokenBudget = 800
				params["tokenBudget"] = float64(800)
				before = noGoalReply
			case "remove budget":
				request.BudgetAction = "remove"
				params["tokenBudget"] = nil
				after = strings.Replace(after, "800", "null", 1)
			case "complete":
				request.Action = "complete"
				request.Objective = ""
				delete(params, "objective")
				params["status"] = "complete"
				after = strings.Replace(pausedReply, "paused", "complete", 1)
			case "clear":
				request.Action = "clear"
				request.Objective = ""
				method = "thread/goal/clear"
				params = map[string]any{"threadId": request.Thread}
				after = noGoalReply
			case "stale":
				before = strings.Replace(before, "800", "900", 1)
			}
			child, scanner, done := goalChangeFixture(t, workspace, request)
			metadata := threadActionFixtureThread(t, workspace, request.Thread, "notLoaded")
			if action == "active thread" {
				metadata = threadActionFixtureThread(t, workspace, request.Thread, "active")
			}
			goalReadFixture(t, child, scanner, 2, "thread/read", metadata)
			if action != "active thread" {
				goalReadFixture(t, child, scanner, 3, "thread/goal/get", before)
			}
			if action == "active thread" || action == "stale" {
				if err := <-done; err == nil || errors.Is(err, ErrThreadActionUnconfirmed) || scanner.Scan() {
					t.Fatal("unsafe goal change reached dispatch")
				}
				return
			}
			if got := threadActionFixtureParams(t, scanner, method, 4); !reflect.DeepEqual(got, params) {
				t.Fatalf("write = %+v, want %+v", got, params)
			}
			if action == "clear" {
				writeThreadActionResponse(t, child, 4, `{"cleared":true}`)
				sendNotification(t, child, "thread/goal/cleared", `{"threadId":"native-thread"}`)
			} else {
				notice := after
				if action == "mismatched notice" {
					notice = pausedReply
				}
				sendNotification(t, child, "thread/goal/updated", `{"threadId":"native-thread","turnId":null,`+notice[1:])
				writeThreadActionResponse(t, child, 4, after)
			}
			if action != "mismatched notice" {
				if action == "changed after write" {
					after = pausedReply
				}
				goalReadFixture(t, child, scanner, 5, "thread/goal/get", after)
				if action != "changed after write" {
					goalReadFixture(t, child, scanner, 6, "thread/read", metadata)
				}
			}
			err := <-done
			if action == "mismatched notice" || action == "changed after write" {
				if !errors.Is(err, ErrThreadActionUnconfirmed) {
					t.Fatalf("missing uncertainty: %v", err)
				}
			} else if err != nil {
				t.Fatal(err)
			}
			if scanner.Scan() {
				t.Fatal("unexpected extra native request")
			}
		})
	}
}
