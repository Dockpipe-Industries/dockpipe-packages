package main

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestInspectScopedThreadGoal(t *testing.T) {
	_, state := fakeEnvironment(t)
	for _, mode := range []string{"goal-ok", "goal-empty", "goal-outside", "goal-moved", "goal-wrong-id"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, mode)
			marker := filepath.Join(t.TempDir(), "extra")
			t.Setenv(fixtureInspectionExtraRPC, marker)
			request := inputMessage{
				Version: 1, Operation: "inspect", Section: "thread_goal", Thread: fixtureThreadID, StateDir: state,
			}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			switch mode {
			case "goal-ok":
				checkEvents(t, messages, "success", "option", "done")
				want := "Provider goal · Paused\nTokens used · 42\nToken budget · 100\nTime used (seconds) · 8\n" +
					"Updated · 2025-01-01T00:00:00Z\n\nObjective\nVerify <local> changes"
				if messages[0].ID != fixtureThreadID || messages[0].Text != want {
					t.Fatalf("unexpected goal projection: %+v", messages[0])
				}
			case "goal-empty":
				checkEvents(t, messages, "success", "done")
			default:
				checkEvents(t, messages, "failure", "done")
			}
			for _, path := range []string{marker, state} {
				if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("unexpected RPC or continuation state at %s", path)
				}
			}
		})
	}
}

func fakeGoalReply(request fakeRequest, mode, marker string) (any, error) {
	if request.Method == "thread/read" {
		if string(request.Params) != `{"includeTurns":false,"threadId":"fixture-thread-id"}` {
			return nil, errors.New("expected a metadata-only read for the selected thread")
		}
		workspace, err := os.Getwd()
		if err != nil {
			return nil, err
		}
		workspace, err = filepath.EvalSymlinks(workspace)
		if err != nil {
			return nil, err
		}
		if mode == "goal-outside" || (mode == "goal-moved" && request.ID == 4) {
			workspace = filepath.Join(workspace, "other")
		}
		return map[string]any{"thread": map[string]string{"id": fixtureThreadID, "cwd": workspace}}, nil
	}
	if request.Method != "thread/goal/get" || string(request.Params) != `{"threadId":"fixture-thread-id"}` {
		return nil, errors.New("expected a goal lookup for the selected thread")
	}
	if mode == "goal-empty" {
		return map[string]any{"goal": nil}, nil
	}
	thread := fixtureThreadID
	if mode == "goal-wrong-id" {
		thread = "another-thread"
	}
	return map[string]any{"goal": map[string]any{
		"threadId":        thread,
		"objective":       "Verify <local> changes",
		"status":          "paused",
		"tokenBudget":     100,
		"tokensUsed":      42,
		"timeUsedSeconds": 8,
		"createdAt":       1735689500,
		"updatedAt":       1735689600,
		"other":           marker,
	}}, nil
}
