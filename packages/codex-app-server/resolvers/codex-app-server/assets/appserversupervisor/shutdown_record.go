package appserversupervisor

import (
	"time"
)

// ShutdownRecord records bounded graceful shutdown and kill escalation without
// preserving child output or protocol data.
type ShutdownRecord struct {
	RequestedAt     time.Time
	GraceExpiredAt  time.Time
	KillRequestedAt time.Time
	ExitedAt        time.Time
	Forced          bool
	ExitSuccessful  bool
	NoChild         bool
}
