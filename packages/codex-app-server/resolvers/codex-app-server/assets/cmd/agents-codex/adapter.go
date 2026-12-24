package main

import (
	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type adapter struct {
	compact         bool
	review          bool
	questionForms   bool
	start           promptDispatch
	supervisor      *appserversupervisor.Supervisor
	policy          appserversupervisor.LifecyclePolicy
	output          *outputStream
	claim           idleClaim
	reservation     *idleReservation
	forkReservation *idleReservation
	forkReleaseErr  error
	forkPoint       string
	forkParent      string
	forkAttempt     string
	state           string
	thread          string
	model           string
	reasoning       string
}
