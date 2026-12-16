package appserversupervisor

type tokenSummaryFields struct {
	Lifetime      *int64 `json:"lifetimeTokens"`
	Peak          *int64 `json:"peakDailyTokens"`
	CurrentStreak *int64 `json:"currentStreakDays"`
	LongestStreak *int64 `json:"longestStreakDays"`
	LongestTurn   *int64 `json:"longestRunningTurnSec"`
}
