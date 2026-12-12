package main

import (
	"context"
	"time"
)

// Setup owns the reservation and may be blocked in an external store.
// Start child teardown immediately and wait for proof of dispatch only
// within the remaining Stop budget.
func (a *adapter) finishStoppedSetup(setup <-chan setupResult, completed outputMessage, knownIdle bool, deadline time.Time) outputMessage {
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	go a.supervisor.Shutdown(ctx)
	select {
	case result := <-setup:
		a.start.finish()
		completed = stoppedSetupOutcome(result, completed)
		return a.finishBy(result, completed, knownIdle, deadline)
	case <-ctx.Done():
		// A ready setup result still establishes whether the prompt was sent.
		select {
		case result := <-setup:
			a.start.finish()
			completed = stoppedSetupOutcome(result, completed)
			return a.finishBy(result, completed, knownIdle, deadline)
		default:
		}
		go a.releaseLateSetup(setup)
		if completed.Type == "" {
			completed = terminal("unknown", "Codex setup did not settle before the Stop deadline.")
		}
		completed.unconfirmedShutdown = true
		return continuationLost(completed)
	}
}

func stoppedSetupOutcome(result setupResult, completed outputMessage) outputMessage {
	if completed.Type != "" {
		return completed
	}
	if result.err != nil && !result.attempted {
		return terminal("cancelled", "")
	}
	return terminal("unknown", "The turn outcome could not be confirmed.")
}

// Never release the thread lock from the timeout path. Only the setup
// result and its outstanding filesystem callbacks can establish that the
// previous claim is safe to restore.
func (a *adapter) releaseLateSetup(setup <-chan setupResult) {
	result := <-setup
	a.start.finish()
	result.claim.finish(context.Background(), func() error {
		return a.reservation.finish(!result.attempted && result.err != nil)
	})
}
