package main

import (
	"bufio"
	"context"
	"errors"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func inspect(parent context.Context,
	input *bufio.Scanner,
	workspace, executable string,
	request appserversupervisor.InspectionRequest,
	cursor string,
	output *outputStream,
) (result outputMessage) {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	go readInspectionCancellation(input, cancel)

	page, err := appserversupervisor.InspectPageWithRequest(ctx, executable, workspace, request, cursor)
	defer func() {
		result.unconfirmedShutdown = errors.Is(err, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	}()
	switch {
	case errors.Is(ctx.Err(), context.Canceled):
		return terminal("cancelled", "")
	case err == nil:
		for _, option := range page.Options {
			output.write(outputMessage{Type: "option", ID: option.ID, Text: option.Text, Efforts: option.Efforts})
		}
		result = terminal("success", "")
		result.NextCursor = page.NextCursor
		return result
	case errors.Is(err, appserversupervisor.ErrInspectionCursor):
		return terminal("failure", "The Codex inspection cursor is invalid or stale.")
	case errors.Is(err, appserversupervisor.ErrInspectionNeedsAccount):
		if request.Section == appserversupervisor.InspectWorkspaceMessages {
			return terminal("failure", "Workspace messages require an existing ChatGPT sign-in.")
		}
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
		if message.invalidControlPayload() {
			continue
		}
		if message.Operation == "cancel" {
			cancel()
			return
		}
	}
}
