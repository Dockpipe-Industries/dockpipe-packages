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
	replyTimer *time.Timer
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

func (d *promptDispatch) requestStop(cancelSetup context.CancelFunc, awaitingReply func() bool) {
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
	d.replyTimer = time.AfterFunc(time.Second, func() {
		if awaitingReply() {
			cancelSetup()
		}
	})
	// Once the supervisor has recorded the turn ID, only the overall
	// startup budget applies. Leave room for audit and early event replay
	// before the host enforces its five-second cancellation limit.
	d.setupTimer = time.AfterFunc(3*time.Second, cancelSetup)
}

func (d *promptDispatch) finish() {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.replyTimer != nil {
		d.replyTimer.Stop()
		d.setupTimer.Stop()
	}
}
