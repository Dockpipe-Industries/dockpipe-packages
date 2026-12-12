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
