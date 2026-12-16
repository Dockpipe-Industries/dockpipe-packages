package appserversupervisor

import "encoding/json"

type threadGoalResponse struct {
	Goal json.RawMessage `json:"goal"`
}
