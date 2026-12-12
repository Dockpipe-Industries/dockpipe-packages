package main

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestStopBeforeCommitPreventsPromptDispatch(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var start promptDispatch
	start.requestStop(cancel, nil)
	if ctx.Err() == nil || !errors.Is(start.commit(), context.Canceled) {
		t.Fatal("Stop must withdraw the prompt before the transport claim is committed")
	}
}

func TestStopDistinguishesTurnReplyFromPendingAudit(t *testing.T) {
	for _, test := range []struct {
		name    string
		pending bool
	}{
		{name: "unanswered", pending: true},
		{name: "accepted"},
	} {
		t.Run(test.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var start promptDispatch
			defer start.finish()
			if err := start.commit(); err != nil {
				t.Fatal(err)
			}
			checked := make(chan struct{})
			start.requestStop(cancel, func() bool {
				close(checked)
				return test.pending
			})
			select {
			case <-checked:
			case <-time.After(2 * time.Second):
				t.Fatal("turn reply deadline was not checked before cleanup")
			}
			if test.pending {
				select {
				case <-ctx.Done():
				case <-time.After(time.Second):
					t.Fatal("unanswered start exceeded its reply grace")
				}
				return
			}
			select {
			case <-ctx.Done():
				t.Fatal("reply timeout cancelled the accepted turn during audit")
			case <-time.After(250 * time.Millisecond):
			}
			select {
			case <-ctx.Done():
			case <-time.After(4 * time.Second):
				t.Fatal("accepted turn has no bounded audit fallback")
			}
		})
	}
}
