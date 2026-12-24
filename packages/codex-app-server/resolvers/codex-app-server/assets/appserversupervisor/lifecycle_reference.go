package appserversupervisor

import (
	"dockpipe.packages/codex-app-server/providersession"
)

// LifecycleReference is the narrow package-facing result of a lifecycle
// operation. Provider thread and turn identifiers are represented only by
// the neutral SessionRef and Correlation fields.
type LifecycleReference struct {
	Session     providersession.SessionRef
	Correlation providersession.Correlation
}
