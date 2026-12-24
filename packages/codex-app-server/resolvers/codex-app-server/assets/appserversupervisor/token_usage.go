package appserversupervisor

type tokenUsage struct {
	TotalTokens        *uint64             `json:"totalTokens"`
	Last               tokenUsageBreakdown `json:"last"`
	Total              tokenUsageBreakdown `json:"total"`
	ModelContextWindow *uint64             `json:"modelContextWindow"`
}
