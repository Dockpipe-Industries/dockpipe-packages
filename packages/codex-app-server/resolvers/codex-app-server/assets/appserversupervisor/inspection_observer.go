package appserversupervisor

import "encoding/json"

type inspectionObserver interface {
	handleNotification(string, json.RawMessage) DisconnectReason
}
