package main

type outputMessage struct {
	ApprovalKind        string            `json:"approval_kind,omitempty"`
	DenialEndsTurn      bool              `json:"denial_ends_turn,omitempty"`
	Type                string            `json:"type"`
	Thread              string            `json:"thread,omitempty"`
	Text                string            `json:"text,omitempty"`
	ID                  string            `json:"id,omitempty"`
	Input               *uint64           `json:"input,omitempty"`
	Output              *uint64           `json:"output,omitempty"`
	CachedInput         *uint64           `json:"cached_input,omitempty"`
	ReasoningOutput     *uint64           `json:"reasoning_output,omitempty"`
	RunTokens           *uint64           `json:"run_tokens,omitempty"`
	ContextWindow       *uint64           `json:"context_window,omitempty"`
	Status              string            `json:"status,omitempty"`
	Efforts             []string          `json:"efforts,omitempty"`
	NextCursor          string            `json:"next_cursor,omitempty"`
	Fields              []questionField   `json:"fields,omitempty"`
	Options             *[]questionOption `json:"options,omitempty"`
	unconfirmedShutdown bool
}
