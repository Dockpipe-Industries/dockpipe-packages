package appserversupervisor

type dailyTokenUsage struct {
	Date   string `json:"startDate"`
	Tokens *int64 `json:"tokens"`
}
