package appserversupervisor

import "encoding/json"

type accountRateLimits struct {
	ReachedType string           `json:"rateLimitReachedType"`
	Primary     *json.RawMessage `json:"primary"`
	Secondary   *json.RawMessage `json:"secondary"`
	Individual  *json.RawMessage `json:"individualLimit"`
}
