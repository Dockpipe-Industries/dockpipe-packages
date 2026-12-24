package precedence

type inputs struct {
	Left     string `json:"left"`
	LeftSet  bool   `json:"left_set"`
	Right    string `json:"right"`
	RightSet bool   `json:"right_set"`
	Fallback string `json:"fallback"`
}
