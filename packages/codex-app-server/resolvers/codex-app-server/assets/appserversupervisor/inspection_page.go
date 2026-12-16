package appserversupervisor

import "encoding/json"

type inspectionPage struct {
	Data       []json.RawMessage `json:"data"`
	NextCursor json.RawMessage   `json:"nextCursor"`
}
