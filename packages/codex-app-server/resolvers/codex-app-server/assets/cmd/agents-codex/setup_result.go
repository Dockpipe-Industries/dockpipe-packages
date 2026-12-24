package main

import (
	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type setupResult struct {
	turn      appserversupervisor.LifecycleReference
	attempted bool
	err       error
	claim     *dispatchClaim
}
