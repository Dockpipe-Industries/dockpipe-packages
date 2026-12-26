package appserversupervisor

import (
	"encoding/json"
)

type eventParams struct {
	ProcessID string          `json:"processId"`
	Stdin     *string         `json:"stdin"`
	ThreadID  string          `json:"threadId"`
	TurnID    string          `json:"turnId"`
	ItemID    string          `json:"itemId"`
	Delta     string          `json:"delta"`
	Message   *string         `json:"message"`
	RequestID json.RawMessage `json:"requestId"`
	Status    json.RawMessage `json:"status"`
	Thread    struct {
		ID string `json:"id"`
	} `json:"thread"`
	Turn struct {
		ID     string          `json:"id"`
		Status json.RawMessage `json:"status"`
		Error  json.RawMessage `json:"error"`
	} `json:"turn"`
	Item struct {
		ID               string            `json:"id"`
		Type             string            `json:"type"`
		Status           string            `json:"status"`
		Text             string            `json:"text"`
		Review           string            `json:"review"`
		Changes          []json.RawMessage `json:"changes"`
		ProcessID        string            `json:"processId"`
		AggregatedOutput string            `json:"aggregatedOutput"`
		ExitCode         *int              `json:"exitCode"`
	} `json:"item"`
	Warning     json.RawMessage   `json:"warning"`
	Error       json.RawMessage   `json:"error"`
	TokenUsage  tokenUsage        `json:"tokenUsage"`
	Plan        []planStep        `json:"plan"`
	Explanation string            `json:"explanation"`
	Diff        string            `json:"diff"`
	Changes     []json.RawMessage `json:"changes"`
}
