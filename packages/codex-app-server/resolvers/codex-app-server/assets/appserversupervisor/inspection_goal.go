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
	goal, err := readGoalReply(raw, threadID)
	if err != nil || goal == nil {
		return nil, err
	}
	return goalOptions(*goal)
}

func readGoalReply(raw json.RawMessage, threadID string) (*threadGoal, error) {
	fields, ok := objectFields(raw, "goal")
	if !ok || !utf8.Valid(raw) {
		return nil, errInspectionResponse
	}
	if string(fields["goal"]) == "null" {
		return nil, nil
	}
	goal, err := parseThreadGoal(fields["goal"], threadID)
	if err != nil {
		return nil, err
	}
	return &goal, nil
}

func goalOptions(goal threadGoal) ([]InspectionOption, error) {
	budget := "Not set"
	if goal.TokenBudget != nil {
		budget = fmt.Sprint(*goal.TokenBudget)
	}
	updated := time.Unix(*goal.Updated, 0).UTC().Format(time.RFC3339)
	text := fmt.Sprintf("Provider goal · %s\nTokens used · %d\nToken budget · %s\nTime used (seconds) · %d\nUpdated · %s\n\nObjective\n%s",
		goal.Status, *goal.TokensUsed, budget, *goal.TimeUsed, updated, goal.Objective)
	if !validToolText(text, maxInspectionMessageBytes) {
		return nil, errInspectionResponse
	}
	return []InspectionOption{{ID: goal.ThreadID, Text: text}}, nil
}

type threadGoal struct {
	ThreadID    string `json:"threadId"`
	Objective   string `json:"objective"`
	Status      string `json:"status"`
	TokensUsed  *int64 `json:"tokensUsed"`
	TokenBudget *int64 `json:"tokenBudget"`
	TimeUsed    *int64 `json:"timeUsedSeconds"`
	Created     *int64 `json:"createdAt"`
	Updated     *int64 `json:"updatedAt"`
}

func parseThreadGoal(raw json.RawMessage, threadID string) (threadGoal, error) {
	var goal threadGoal
	if !utf8.Valid(raw) || !uniqueJSONObjectKeys(raw, "threadId", "objective", "status", "tokensUsed",
		"tokenBudget", "timeUsedSeconds", "createdAt", "updatedAt") || json.Unmarshal(raw, &goal) != nil {
		return threadGoal{}, errInspectionResponse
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
	if goal.TokenBudget != nil && *goal.TokenBudget < 0 {
		return threadGoal{}, errInspectionResponse
	}
	if goal.ThreadID != threadID || status == "" || strings.TrimSpace(goal.Objective) == "" ||
		goal.TokensUsed == nil || *goal.TokensUsed < 0 || goal.TimeUsed == nil || *goal.TimeUsed < 0 ||
		goal.Created == nil || goal.Updated == nil || *goal.Created < 0 ||
		*goal.Updated < *goal.Created || *goal.Updated > lastUnixSecond {
		return threadGoal{}, errInspectionResponse
	}

	goal.Status = status
	return goal, nil
}
