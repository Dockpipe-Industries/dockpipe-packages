package main

import (
	"context"
	"sync"
	"time"
)

// Stop and the final pre-write callback must agree on whether the prompt
// can still be withdrawn. The thread notification precedes this boundary.
type promptDispatch struct {
	mu         sync.Mutex
	committed  bool
	stopping   bool
	setupTimer *time.Timer
}

func (d *promptDispatch) commit() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.stopping {
		return context.Canceled
	}
	d.committed = true
	return nil
}

func (d *promptDispatch) requestStop(cancelSetup context.CancelFunc) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.stopping {
		return
	}
	d.stopping = true
	if !d.committed {
		cancelSetup()
		return
	}
	// The host allows five seconds from Stop to forced teardown. Use
	// the full setup allowance for the correlated turn ID and audit,
	// reserving the last two seconds for interrupt and child cleanup.
	d.setupTimer = time.AfterFunc(dispatchStopDeadline, cancelSetup)
}

func (d *promptDispatch) finish() {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.setupTimer != nil {
		d.setupTimer.Stop()
	}
}
