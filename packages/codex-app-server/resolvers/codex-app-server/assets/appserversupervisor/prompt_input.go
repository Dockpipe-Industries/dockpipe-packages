package appserversupervisor

// PromptInput is transient user input and is never written to adapter stores.
type PromptInput struct {
	Text  string
	Image InlineImage
}
