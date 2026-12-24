package appserversupervisor

// DurableIdentity supplies package-owned opaque references that remain unique
// across short-lived consumer processes. It carries no provider or prompt
// data; recovery still requires a separately persisted verified-idle snapshot.
type DurableIdentity struct {
	RecoveryEvidence     string
	ProcessIncarnationID string
	ConnectionID         string
}
