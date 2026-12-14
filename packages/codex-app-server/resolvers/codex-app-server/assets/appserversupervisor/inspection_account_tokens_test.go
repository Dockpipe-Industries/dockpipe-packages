package appserversupervisor

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

func TestAccountTokenSummaryPreservesUnknownAndZero(t *testing.T) {
	rows, err := projectAccountTokens(json.RawMessage(`{"summary":{"lifetimeTokens":null,"currentStreakDays":0},"dailyUsageBuckets":null}`))
	if err != nil || len(rows) != 1 || rows[0].ID != "summary" || rows[0].Text != "Current streak (days) · 0" {
		t.Fatalf("unexpected partial summary: %+v, %v", rows, err)
	}
	rows, err = projectAccountTokens(json.RawMessage(`{"summary":{}}`))
	if err != nil || len(rows) != 0 {
		t.Fatalf("empty account response returned %+v, %v", rows, err)
	}
}

func TestAccountTokenHistoryRejectsInvalidRowsWithoutPartialTotals(t *testing.T) {
	for _, raw := range []string{
		`{}`,
		`{"summary":null}`,
		`{"summary":{},"Summary":{}}`,
		`{"summary":{"longestStreakDays":-1}}`,
		`{"summary":{"peakDailyTokens":1.1}}`,
		`{"summary":{"lifetimeTokens":1,"lifetimeTokens":2}}`,
		`{"summary":{"lifetimeTokens":9223372036854775808}}`,
		`{"summary":{"lifetimeTokens":42},"dailyUsageBuckets":[{"startDate":"2026-02-29","tokens":3}]}`,
		`{"summary":{},"dailyUsageBuckets":[{"startDate":"2026-02-01","tokens":null}]}`,
		`{"summary":{},"dailyUsageBuckets":[{"startDate":"2026-02-01","tokens":-1}]}`,
		`{"summary":{},"dailyUsageBuckets":[{"startDate":"2026-02-01","tokens":0,"Tokens":9}]}`,
		`{"summary":{},"dailyUsageBuckets":[{"startDate":"2026-02-01","tokens":3},{"startDate":"2026-02-01","tokens":4}]}`,
	} {
		rows, err := projectAccountTokens(json.RawMessage(raw))
		if !errors.Is(err, errInspectionResponse) || rows != nil {
			t.Errorf("input %s produced %+v, %v", raw, rows, err)
		}
	}
}

func TestAccountTokenHistoryFitsInspectionBudget(t *testing.T) {
	start := time.Date(2015, 1, 1, 0, 0, 0, 0, time.UTC)
	var days []string
	for i := 0; i < (maxInspectionRows-1)*accountDaysPerOption; i++ {
		date := start.AddDate(0, 0, i).Format(time.DateOnly)
		days = append(days, fmt.Sprintf(`{"startDate":"%s","tokens":9223372036854775807}`, date))
	}
	response := func() json.RawMessage {
		return json.RawMessage(`{"summary":{"peakDailyTokens":12},"dailyUsageBuckets":[` + strings.Join(days, ",") + `]}`)
	}
	rows, err := projectAccountTokens(response())
	if err != nil || len(rows) != maxInspectionRows {
		t.Fatalf("expected full inspection page, got %d rows, %v", len(rows), err)
	}
	previous := ""
	for _, row := range rows[1:] {
		lines := strings.Split(row.Text, "\n")
		if len(row.Text) > 4096 || len(lines) != accountDaysPerOption {
			t.Fatalf("invalid daily group %q", row.ID)
		}
		for _, line := range lines {
			if previous != "" && previous <= line {
				t.Fatalf("days out of order: %s, %s", previous, line)
			}
			previous = line
		}
	}
	days = append(days, `{"startDate":"2014-12-31","tokens":0}`)
	if rows, err := projectAccountTokens(response()); !errors.Is(err, errInspectionResponse) || rows != nil {
		t.Fatalf("over-limit inspection returned %d rows, %v", len(rows), err)
	}
}
