package appserversupervisor

type nativeFileText struct {
	Type     string           `json:"type"`
	Text     string           `json:"text"`
	Elements []nativeFileSpan `json:"text_elements"`
}
