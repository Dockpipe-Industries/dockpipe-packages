package main

import (
	"context"
	"errors"
	"testing"
)

func TestStopBeforeCommitPreventsPromptDispatch(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var start promptDispatch
	start.requestStop(cancel)
	if ctx.Err() == nil || !errors.Is(start.commit(), context.Canceled) {
		t.Fatal("Stop must withdraw the prompt before the transport claim is committed")
	}
}

func TestCommittedStartCanFinishBeforeHostTeardown(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var start promptDispatch
	defer start.finish()
	if err := start.commit(); err != nil {
		t.Fatal(err)
	}
	start.requestStop(cancel)
	timer := start.setupTimer
	start.requestStop(cancel)
	if timer == nil || start.setupTimer != timer || ctx.Err() != nil {
		t.Fatal("duplicate Stop changed the committed start deadline")
	}
	start.finish()
	if timer.Stop() {
		t.Fatal("setup completed without releasing its timer")
	}
}
