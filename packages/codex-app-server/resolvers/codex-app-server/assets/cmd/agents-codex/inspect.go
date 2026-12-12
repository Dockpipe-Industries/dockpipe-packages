package main

import (
	"bufio"
	"context"
	"errors"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func inspect(parent context.Context, input *bufio.Scanner, workspace, executable string, request appserversupervisor.InspectionRequest, output *outputStream) (result outputMessage) {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go readInspectionCancellation(input, cancel)

	options, err := appserversupervisor.InspectWithRequest(ctx, executable, workspace, request)
	defer func() {
		result.unconfirmedShutdown = errors.Is(err, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	}()
	switch {
	case errors.Is(ctx.Err(), context.Canceled):
		return terminal("cancelled", "")
	case err == nil:
		for _, option := range options {
			output.write(outputMessage{Type: "option", ID: option.ID, Text: option.Text, Efforts: option.Efforts})
		}
		return terminal("success", "")
	case errors.Is(err, appserversupervisor.ErrInspectionNeedsAccount):
		return terminal("failure", "Codex usage is available with an existing ChatGPT sign-in.")
	default:
		return terminal("failure", "Codex could not inspect the requested section.")
	}
}

// readInspectionCancellation keeps inspect usable as a one-shot request with
// closed input while allowing the Agents session to cancel it explicitly.
func readInspectionCancellation(input *bufio.Scanner, cancel context.CancelFunc) {
	for input.Scan() {
		message, err := decodeMessage(input.Bytes())
		if err != nil {
			return
		}
		if message.Image != nil || message.TerminalOutput || message.Search != nil || message.Thread != "" {
			continue
		}
		if message.Operation == "cancel" {
			cancel()
			return
		}
	}
}
