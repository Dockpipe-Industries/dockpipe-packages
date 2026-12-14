package appserversupervisor

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"
	"unicode/utf8"
)

// A goal response carries no workspace. Verify the selected thread on both
// sides of the read, including when the provider reports no goal.
func (s *Supervisor) inspectThreadGoal(ctx context.Context, client *protocolClient,
	workspace, threadID string,
) ([]InspectionOption, error) {
	if err := s.verifyInspectionThread(ctx, client, workspace, threadID); err != nil {
		return nil, err
	}
	raw, err := s.lifecycleRequest(ctx, client, "thread/goal/get", map[string]any{"threadId": threadID})
	if err != nil {
		return nil, err
	}
	if err := s.verifyInspectionThread(ctx, client, workspace, threadID); err != nil {
		return nil, err
	}
	return projectThreadGoal(raw, threadID)
}

func projectThreadGoal(raw json.RawMessage, threadID string) ([]InspectionOption, error) {
	var response struct {
		Goal json.RawMessage `json:"goal"`
	}
	if !utf8.Valid(raw) || !uniqueJSONObjectKeys(raw, "goal") || json.Unmarshal(raw, &response) != nil {
		return nil, errInspectionResponse
	}
	if string(response.Goal) == "null" {
		return nil, nil
	}
	var goal struct {
		ThreadID    string `json:"threadId"`
		Objective   string `json:"objective"`
		Status      string `json:"status"`
		TokensUsed  *int64 `json:"tokensUsed"`
		TokenBudget *int64 `json:"tokenBudget"`
		TimeUsed    *int64 `json:"timeUsedSeconds"`
		Created     *int64 `json:"createdAt"`
		Updated     *int64 `json:"updatedAt"`
	}
	if !uniqueJSONObjectKeys(response.Goal, "threadId", "objective", "status", "tokensUsed",
		"tokenBudget", "timeUsedSeconds", "createdAt", "updatedAt") || json.Unmarshal(response.Goal, &goal) != nil {
		return nil, errInspectionResponse
	}

	status := map[string]string{
		"active":        "Active",
		"paused":        "Paused",
		"blocked":       "Blocked",
		"usageLimited":  "Usage limit reached",
		"budgetLimited": "Token budget reached",
		"complete":      "Complete",
	}[goal.Status]
	const lastUnixSecond = 253402300799
	if goal.ThreadID != threadID || status == "" || strings.TrimSpace(goal.Objective) == "" ||
		goal.TokensUsed == nil || *goal.TokensUsed < 0 || goal.TimeUsed == nil || *goal.TimeUsed < 0 ||
		goal.Created == nil || goal.Updated == nil || *goal.Created < 0 ||
		*goal.Updated < *goal.Created || *goal.Updated > lastUnixSecond {
		return nil, errInspectionResponse
	}

	budget := "Not set"
	if goal.TokenBudget != nil {
		if *goal.TokenBudget < 0 {
			return nil, errInspectionResponse
		}
		budget = fmt.Sprint(*goal.TokenBudget)
	}
	updated := time.Unix(*goal.Updated, 0).UTC().Format(time.RFC3339)
	text := fmt.Sprintf("Provider goal · %s\nTokens used · %d\nToken budget · %s\nTime used (seconds) · %d\nUpdated · %s\n\nObjective\n%s",
		status, *goal.TokensUsed, budget, *goal.TimeUsed, updated, goal.Objective)
	if !validToolText(text, maxInspectionMessageBytes) {
		return nil, errInspectionResponse
	}
	return []InspectionOption{{ID: threadID, Text: text}}, nil
}
