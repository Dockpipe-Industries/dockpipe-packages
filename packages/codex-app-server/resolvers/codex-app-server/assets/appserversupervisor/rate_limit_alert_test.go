package appserversupervisor

import "testing"

func TestRateLimitAlertRequiresExplicitReason(t *testing.T) {
	for _, reason := range []string{
		"rate_limit_reached", "workspace_owner_credits_depleted", "workspace_member_credits_depleted",
		"workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached",
	} {
		if !reportsRateLimit([]byte(`{"rateLimits":{"rateLimitReachedType":"` + reason + `"}}`)) {
			t.Errorf("missed %s", reason)
		}
	}
	for _, notice := range []string{
		`{"rateLimits":{"primary":{"usedPercent":100}}}`,
		`{"rateLimits":{"rateLimitReachedType":"unknown"}}`,
		`{"rateLimits":{"rateLimitReachedType":null}}`,
		`{"rateLimits":{"rateLimitReachedType":0}}`,
		`{"rateLimits":{},"rateLimits":{"rateLimitReachedType":"rate_limit_reached"}}`,
		`{"rateLimits":{"RateLimitReachedType":"rate_limit_reached"}}`,
		`{"rateLimits":{"rateLimitReachedType":null,"rateLimitReachedType":"rate_limit_reached"}}`,
	} {
		if reportsRateLimit([]byte(notice)) {
			t.Errorf("unexpected alert for %s", notice)
		}
	}
}
