package appserversupervisor

import (
	"encoding/json"
)

type turnResponse struct {
	Thread struct {
		ID string `json:"id"`
	} `json:"thread"`
	Turn struct {
		ID     string          `json:"id"`
		Status json.RawMessage `json:"status"`
	} `json:"turn"`
}
