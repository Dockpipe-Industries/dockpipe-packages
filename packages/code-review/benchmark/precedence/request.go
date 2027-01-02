package precedence

type request struct {
	Source       sourceFacts   `json:"source"`
	Observations []observation `json:"observations"`
}
