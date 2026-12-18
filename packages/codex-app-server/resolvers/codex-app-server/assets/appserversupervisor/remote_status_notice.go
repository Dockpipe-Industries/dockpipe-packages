package appserversupervisor

// Remote status belongs to the server process. Keep only fixed display labels,
// never the native host, installation or environment identity.
type remoteStatusNotice struct {
	current string
	shown   string
	count   int
}
