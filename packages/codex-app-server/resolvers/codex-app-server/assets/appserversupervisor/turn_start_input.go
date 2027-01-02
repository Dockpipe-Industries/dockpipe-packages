package appserversupervisor

import (
	"encoding/json"
)

type turnStartInput struct {
	outputSchema   json.RawMessage
	fileReferences []string
	items          []any
	hasImage       bool
	review         *ReviewTarget
	compact        bool
	detached       bool
	skillIDs       []string
}
