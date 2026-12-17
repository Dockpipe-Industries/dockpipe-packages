package appserversupervisor

import "encoding/json"

// An exhausted window alone does not establish that a limit was reached.
// Forward only an explicit, recognized reason and discard all account fields.
func reportsRateLimit(raw json.RawMessage) bool {
	var notice struct {
		RateLimits json.RawMessage `json:"rateLimits"`
	}
	if !uniqueJSONObjectKeys(raw, "rateLimits") || json.Unmarshal(raw, &notice) != nil {
		return false
	}
	var limits struct {
		Reason string `json:"rateLimitReachedType"`
	}
	return uniqueJSONObjectKeys(notice.RateLimits, "rateLimitReachedType") &&
		json.Unmarshal(notice.RateLimits, &limits) == nil && usageLimitNotice(limits.Reason) != ""
}
