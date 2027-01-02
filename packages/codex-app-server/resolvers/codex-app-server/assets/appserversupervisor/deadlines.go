package appserversupervisor

import (
	"time"
)

// Deadlines bound the supervisor itself. They are not a substitute for future
// native workspace-write, writable-root, network, or review policy on turns.
type Deadlines struct {
	Startup  time.Duration
	Shutdown time.Duration
	Kill     time.Duration
	Liveness time.Duration
	Request  time.Duration
}
