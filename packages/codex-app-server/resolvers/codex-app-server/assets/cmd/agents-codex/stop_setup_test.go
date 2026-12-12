package main

import (
	"context"
	"errors"
	"io"
	"os"
	"strings"
	"testing"
	"time"
)

func TestStopUsesSetupDispatchEvidence(t *testing.T) {
	rejected := setupResult{err: context.Canceled}
	if result := stoppedSetupOutcome(rejected, outputMessage{}); result.Status != "cancelled" {
		t.Fatal("setup proved the prompt was never sent", result)
	}
	for _, setup := range []setupResult{{attempted: true, err: context.Canceled}, {attempted: true}} {
		if result := stoppedSetupOutcome(setup, outputMessage{}); result.Status != "unknown" {
			t.Fatal("a possible dispatch was reported as withdrawn", result)
		}
		if result := stoppedSetupOutcome(setup, terminal("success", "")); result.Status != "success" {
			t.Fatal("setup replaced a confirmed turn result", result)
		}
	}
}

func TestStalledSetupKeepsClaimUntilDeliveryIsKnown(t *testing.T) {
	for _, attempted := range []bool{false, true} {
		name := "unsent"
		if attempted {
			name = "possible write"
		}
		t.Run(name, func(t *testing.T) {
			workspace, state := fakeEnvironment(t)
			output := newOutputStream(io.Discard, nil)
			defer output.close()
			bridge, err := newAdapter(inputMessage{StateDir: state}, workspace, "codex", output)
			if err != nil {
				t.Fatal(err)
			}
			path, prior, _, owner := consumedClaimFixture(t)
			bridge.reservation = owner
			setup := make(chan setupResult, 1)
			result := make(chan outputMessage, 1)
			go func() {
				result <- bridge.finishStoppedSetup(setup, outputMessage{}, false, time.Now().Add(50*time.Millisecond))
			}()
			select {
			case message := <-result:
				if message.Status != "unknown" || !message.unconfirmedShutdown {
					t.Fatal("stalled setup did not report uncertainty", message)
				}
			case <-time.After(time.Second):
				t.Fatal("setup ignored the Stop deadline")
			}

			if lock, err := acquireClaimLock(path + ".lock"); err == nil {
				lock.Close()
				t.Fatal("setup reservation was released before delivery evidence arrived")
			}
			setup <- setupResult{err: context.Canceled, attempted: attempted}
			deadline := time.Now().Add(2 * time.Second)
			for {
				lock, err := acquireClaimLock(path + ".lock")
				if err == nil {
					lock.Close()
					break
				}
				if time.Now().After(deadline) {
					t.Fatal("settled setup did not release the claim", err)
				}
				time.Sleep(5 * time.Millisecond)
			}
			reservation, err := reserveIdle(path, strings.Repeat("d", 48), inputMessage{})
			if attempted {
				if reservation != nil || !errors.Is(err, os.ErrNotExist) {
					t.Fatal("a possibly dispatched turn was made reusable", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			defer reservation.finish(true)
			if reservation.claim != prior {
				t.Fatal("the wrong predecessor was restored")
			}
		})
	}
}
