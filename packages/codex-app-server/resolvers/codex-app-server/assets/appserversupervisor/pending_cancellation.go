package appserversupervisor

import (
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

type pendingCancellation struct {
	intent                providersession.CancellationIntent
	interruptAcknowledged bool
	expired               bool
	timer                 *time.Timer
}
