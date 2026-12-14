package appserversupervisor

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestThreadGoalPreviewRejectsAmbiguousOrOversizedState(t *testing.T) {
	const valid = `{"goal":{"threadId":"thread","status":"active","objective":"A","tokensUsed":0,"timeUsedSeconds":1,"createdAt":2,"updatedAt":3}}`
	rows, err := projectThreadGoal(json.RawMessage(valid), "thread")
	if err != nil || len(rows) != 1 || !strings.Contains(rows[0].Text, "Token budget · Not set") {
		t.Fatalf("missing budget was not preserved: %+v, %v", rows, err)
	}
	for _, invalid := range []string{
		`{}`,
		`{"goal":null,"goal":null}`,
		strings.Replace(valid, `"active"`, `"unknown"`, 1),
		strings.Replace(valid, `"A"`, `" "`, 1),
		strings.Replace(valid, `"A"`, `"\u202e"`, 1),
		strings.Replace(valid, "A", strings.Repeat("é", 2048), 1),
		strings.Replace(valid, `"tokensUsed":0`, `"tokensUsed":null`, 1),
		strings.Replace(valid, `"tokensUsed":0`, `"tokensUsed":0,"TokensUsed":1`, 1),
		strings.Replace(valid, `"tokensUsed":0`, `"tokensUsed":0,"tokenBudget":-1`, 1),
		strings.Replace(valid, `"updatedAt":3`, `"updatedAt":1`, 1),
	} {
		rows, err := projectThreadGoal(json.RawMessage(invalid), "thread")
		if !errors.Is(err, errInspectionResponse) || rows != nil {
			t.Errorf("invalid goal yielded %+v, %v", rows, err)
		}
	}
}
