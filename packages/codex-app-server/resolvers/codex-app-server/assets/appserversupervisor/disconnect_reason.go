package appserversupervisor

// DisconnectReason is a closed, safe classification. It never contains a
// child exit message, provider response, or transport payload.
type DisconnectReason string
