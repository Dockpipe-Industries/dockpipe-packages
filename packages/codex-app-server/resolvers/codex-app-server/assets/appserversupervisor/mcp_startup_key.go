package appserversupervisor

import "crypto/sha256"

type mcpStartupKey struct {
	thread string
	server [sha256.Size]byte
}
