package appserversupervisor

import (
	"crypto/sha256"
)

type resolvedLifecyclePolicy struct {
	policy LifecyclePolicy
	key    [sha256.Size]byte
}
