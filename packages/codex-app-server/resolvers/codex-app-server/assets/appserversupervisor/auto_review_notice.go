package appserversupervisor

import "encoding/json"

type autoReviewNotice struct {
	ThreadID       string          `json:"threadId"`
	TurnID         string          `json:"turnId"`
	ReviewID       string          `json:"reviewId"`
	TargetItemID   *string         `json:"targetItemId"`
	StartedAt      *int64          `json:"startedAtMs"`
	CompletedAt    *int64          `json:"completedAtMs"`
	DecisionSource string          `json:"decisionSource"`
	Action         json.RawMessage `json:"action"`
	Review         json.RawMessage `json:"review"`
}
