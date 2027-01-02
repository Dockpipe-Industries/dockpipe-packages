package precedence

type sourceFacts struct {
	Name          string      `json:"name"`
	First         string      `json:"first"`
	Second        string      `json:"second"`
	DefaultName   string      `json:"default_name"`
	Kind          string      `json:"kind"`
	Nullable      bool        `json:"nullable"`
	FirstFlag     string      `json:"first_flag"`
	SecondFlag    string      `json:"second_flag"`
	Documentation string      `json:"documentation"`
	Gap           string      `json:"gap"`
	Literals      []string    `json:"literals"`
	Examples      []assertion `json:"examples"`
}
