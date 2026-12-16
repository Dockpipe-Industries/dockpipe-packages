package appserversupervisor

import "encoding/json"

type accountTokenResponse struct {
	Summary json.RawMessage   `json:"summary"`
	Days    []json.RawMessage `json:"dailyUsageBuckets"`
}
