package appserversupervisor

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"
)

// Keep the complete account history within the existing 64-option inspection
// contract. A group of 64 dates and int64 counts fits in one 4096-byte option.
const accountDaysPerOption = 64

func projectAccountTokens(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		Summary json.RawMessage   `json:"summary"`
		Days    []json.RawMessage `json:"dailyUsageBuckets"`
	}
	if !uniqueJSONObjectKeys(raw, "summary", "dailyUsageBuckets") || json.Unmarshal(raw, &response) != nil ||
		len(response.Days) > (maxInspectionRows-1)*accountDaysPerOption {
		return nil, errInspectionResponse
	}

	summary, err := accountTokenSummary(response.Summary)
	if err != nil {
		return nil, err
	}
	var options []InspectionOption
	if summary != "" {
		options = append(options, InspectionOption{ID: "summary", Text: summary})
	}

	counts := make(map[string]int64, len(response.Days))
	dates := make([]string, 0, len(response.Days))
	for _, item := range response.Days {
		var day struct {
			Date   string `json:"startDate"`
			Tokens *int64 `json:"tokens"`
		}
		if !uniqueJSONObjectKeys(item, "startDate", "tokens") || json.Unmarshal(item, &day) != nil ||
			day.Tokens == nil || *day.Tokens < 0 {
			return nil, errInspectionResponse
		}
		_, duplicate := counts[day.Date]
		if _, err := time.Parse(time.DateOnly, day.Date); err != nil || duplicate {
			return nil, errInspectionResponse
		}
		counts[day.Date] = *day.Tokens
		dates = append(dates, day.Date)
	}

	sort.Sort(sort.Reverse(sort.StringSlice(dates)))
	for start := 0; start < len(dates); start += accountDaysPerOption {
		end := min(start+accountDaysPerOption, len(dates))
		lines := make([]string, 0, end-start)
		for _, date := range dates[start:end] {
			lines = append(lines, fmt.Sprintf("%s · %d tokens", date, counts[date]))
		}
		options = append(options, InspectionOption{
			ID:   "daily-" + dates[start],
			Text: strings.Join(lines, "\n"),
		})
	}
	return options, nil
}

func accountTokenSummary(raw json.RawMessage) (string, error) {
	var summary struct {
		Lifetime      *int64 `json:"lifetimeTokens"`
		Peak          *int64 `json:"peakDailyTokens"`
		CurrentStreak *int64 `json:"currentStreakDays"`
		LongestStreak *int64 `json:"longestStreakDays"`
		LongestTurn   *int64 `json:"longestRunningTurnSec"`
	}
	if !uniqueJSONObjectKeys(raw, "lifetimeTokens", "peakDailyTokens", "currentStreakDays",
		"longestStreakDays", "longestRunningTurnSec") || json.Unmarshal(raw, &summary) != nil {
		return "", errInspectionResponse
	}

	var lines []string
	for _, metric := range []struct {
		label string
		value *int64
	}{
		{"Lifetime tokens", summary.Lifetime},
		{"Peak daily tokens", summary.Peak},
		{"Current streak (days)", summary.CurrentStreak},
		{"Longest streak (days)", summary.LongestStreak},
		{"Longest turn (seconds)", summary.LongestTurn},
	} {
		if metric.value == nil {
			continue
		}
		if *metric.value < 0 {
			return "", errInspectionResponse
		}
		lines = append(lines, fmt.Sprintf("%s · %d", metric.label, *metric.value))
	}
	return strings.Join(lines, "\n"), nil
}
