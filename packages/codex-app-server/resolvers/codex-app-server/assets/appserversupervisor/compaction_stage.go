package appserversupervisor

type compactionStage uint8

const (
	noCompaction compactionStage = iota
	compactionPending
	compactionFinished
)
