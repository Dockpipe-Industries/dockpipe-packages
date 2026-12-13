package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
)

func forkPointFixture(t *testing.T, count int) json.RawMessage {
	t.Helper()
	turns := make([]map[string]any, count)
	for i := range turns {
		status := "completed"
		if i == 1 {
			status = "interrupted"
		}
		turns[i] = map[string]any{
			"id": fmt.Sprintf("native-%d", i), "status": status,
			"items": []any{map[string]any{
				"type":    "userMessage",
				"content": []any{map[string]string{"type": "text", "text": fmt.Sprintf("Prompt %d", i)}},
			}},
		}
	}
	raw, err := json.Marshal(turns)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestForkPointsScopePagingAndEligibility(t *testing.T) {
	raw := forkPointFixture(t, 67)
	history, err := inspectForkHistory(raw, "/workspace", "source")
	if err != nil {
		t.Fatal(err)
	}
	page, err := history.page("/workspace", "source", inspectionHistoryCursor{})
	if err != nil || len(page.Options) != 64 || page.NextCursor == "" {
		t.Fatalf("missing recent page: %v", err)
	}
	cursor, err := decodeInspectionHistoryCursor(page.NextCursor, "/workspace", "source", forkPointScope)
	if err != nil {
		t.Fatal(err)
	}
	earlier, err := history.page("/workspace", "source", cursor)
	if err != nil || len(earlier.Options) != 2 || earlier.NextCursor != "" || earlier.Options[0].Text != "Turn 1 · Prompt 0" || earlier.Options[1].Text != "Turn 3 · Prompt 2" {
		t.Fatalf("incorrect earlier choices: %+v %v", earlier, err)
	}
	if _, err := decodeInspectionHistoryCursor(page.NextCursor, "/workspace", "source", ""); err == nil {
		t.Fatal("fork cursor accepted for ordinary message browsing")
	}
	for _, scope := range []struct {
		workspace, thread string
		turns             json.RawMessage
	}{
		{"/other", "source", raw}, {"/workspace", "other", raw}, {"/workspace", "source", forkPointFixture(t, 68)},
	} {
		changed, err := inspectForkHistory(scope.turns, scope.workspace, scope.thread)
		if err != nil {
			t.Fatal(err)
		}
		if _, found := changed.positions[earlier.Options[0].ID]; found {
			t.Fatal("selection survived workspace, parent or history change")
		}
	}
	cursor.digest[0]++
	if _, err := history.page("/workspace", "source", cursor); !errors.Is(err, ErrInspectionCursor) {
		t.Fatal("accepted stale page")
	}
}

func TestForkPointChecksExactHistoryBeforeAndAfterFork(t *testing.T) {
	for _, scenario := range []string{"success", "stale", "active", "extra", "missing", "reordered"} {
		t.Run(scenario, func(t *testing.T) {
			f := newForkFixture(t, true)
			parent := f.parent.Session.SessionID
			workspace := f.policy.Workspace
			raw := forkPointFixture(t, 4)
			history, err := inspectForkHistory(raw, workspace, parent)
			if err != nil {
				t.Fatal(err)
			}
			point := history.points[1].ID
			result := make(chan forkResult, 1)
			go func() {
				reference, err := f.supervisor.ForkThreadAt(context.Background(), f.policy, f.parent, point)
				result <- forkResult{reference, err}
			}()
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 2)
			writeForkReply(t, f.child, 2, forkFixtureList(workspace, parent, nil))
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 3)
			writeForkReply(t, f.child, 3, forkFixtureRead(workspace, parent, "idle"))
			read := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 4))
			if read["includeTurns"] != true || read["threadId"] != parent {
				t.Fatal("missing scoped history read")
			}
			status := "idle"
			if scenario == "active" {
				status = "active"
			}
			if scenario == "stale" {
				raw = json.RawMessage(strings.Replace(string(raw), "Prompt 0", "changed", 1))
			}
			metadata := forkFixtureRead(workspace, parent, status)
			metadata["thread"].(map[string]any)["turns"] = raw
			writeForkReply(t, f.child, 4, metadata)
			if scenario != "stale" && scenario != "active" {
				request := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/fork", 5))
				if request["lastTurnId"] != "native-2" || request["threadId"] != parent {
					t.Fatalf("wrong fork boundary: %v", request)
				}
				ids := []string{"native-0", "native-1", "native-2"}
				switch scenario {
				case "extra":
					ids = append(ids, "native-3")
				case "missing":
					ids = ids[1:]
				case "reordered":
					ids[0], ids[1] = ids[1], ids[0]
				}
				turns := make([]copiedTurn, len(ids))
				for i, id := range ids {
					turns[i].ID = id
				}
				reply := forkFixtureReply(f.policy, parent, "child")
				reply["thread"].(map[string]any)["turns"] = turns
				writeForkReply(t, f.child, 5, reply)
			}
			outcome := awaitRecoveryResult(t, f.child, result)
			if scenario == "success" {
				if outcome.err != nil || outcome.reference.Session.SessionID != "child" {
					t.Fatalf("valid selection failed: %+v", outcome)
				}
			} else if !errors.Is(outcome.err, ErrForkRejected) || outcome.reference != (LifecycleReference{}) {
				t.Fatalf("unexpected fork result: %+v", outcome)
			}
		})
	}
}
