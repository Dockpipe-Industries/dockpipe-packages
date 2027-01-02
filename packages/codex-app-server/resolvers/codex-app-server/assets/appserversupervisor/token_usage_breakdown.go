package appserversupervisor

type tokenUsageBreakdown struct {
	CachedInputTokens     *uint64 `json:"cachedInputTokens"`
	InputTokens           *uint64 `json:"inputTokens"`
	OutputTokens          *uint64 `json:"outputTokens"`
	ReasoningOutputTokens *uint64 `json:"reasoningOutputTokens"`
	TotalTokens           *uint64 `json:"totalTokens"`
}
