package appserversupervisor

type modelCapabilities struct {
	ImageGeneration *bool `json:"imageGeneration"`
	NamespaceTools  *bool `json:"namespaceTools"`
	WebSearch       *bool `json:"webSearch"`
}
