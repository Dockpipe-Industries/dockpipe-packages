package appserversupervisor

type inspectedFeatureFlag struct {
	Name           string `json:"name"`
	Stage          string `json:"stage"`
	Enabled        *bool  `json:"enabled"`
	DefaultEnabled *bool  `json:"defaultEnabled"`
}
