package appserversupervisor

import (
	"context"
)

// Launcher starts a direct host child. It must honor ctx during startup and
// must not start a listener, shell, or fallback process.
type Launcher interface {
	Start(context.Context) (Child, error)
	validateLaunch() error
}
