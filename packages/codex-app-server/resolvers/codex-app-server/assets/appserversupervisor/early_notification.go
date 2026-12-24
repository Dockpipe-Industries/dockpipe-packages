package appserversupervisor

import (
	"encoding/json"
)

type earlyNotification struct {
	method string
	raw    json.RawMessage
}
