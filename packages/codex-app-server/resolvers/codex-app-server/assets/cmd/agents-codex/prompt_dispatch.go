package main

import (
	"context"
	"sync"
	"time"
)

// Stop and the final pre-write callback must agree on whether the prompt
// can still be withdrawn. The thread notification precedes this boundary.
type promptDispatch struct {
	mu        sync.Mutex
	committed bool
	stopping  bool
	grace     *time.Timer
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
	// The write may already have reached Codex. Give turn/start a bounded
	// chance to supply the exact ID needed for turn/interrupt.
	d.grace = time.AfterFunc(time.Second, cancelSetup)
}

func (d *promptDispatch) finish() {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.grace != nil {
		d.grace.Stop()
	}
}
