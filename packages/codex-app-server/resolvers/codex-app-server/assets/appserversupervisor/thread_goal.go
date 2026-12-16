package appserversupervisor

type threadGoal struct {
	ThreadID    string `json:"threadId"`
	Objective   string `json:"objective"`
	Status      string `json:"status"`
	TokensUsed  *int64 `json:"tokensUsed"`
	TokenBudget *int64 `json:"tokenBudget"`
	TimeUsed    *int64 `json:"timeUsedSeconds"`
	Created     *int64 `json:"createdAt"`
	Updated     *int64 `json:"updatedAt"`
}
