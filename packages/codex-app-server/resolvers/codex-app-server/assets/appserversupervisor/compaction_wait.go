package appserversupervisor

type compactionWait struct {
	ready   chan struct{}
	applied chan struct{}
}
