package appserversupervisor

import "sync/atomic"

type goalChangeObserver struct {
	request  ThreadGoalChange
	started  atomic.Bool
	receipt  chan *threadGoal
	notices  int
	received bool
}
