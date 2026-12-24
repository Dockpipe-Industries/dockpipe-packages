package precedence

type assertion struct {
	Arguments inputs `json:"arguments"`
	Want      string `json:"want"`
}
