package main

import (
	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type turnPrompt struct {
	schema         string
	fileReferences []string
	skillIDs       []string
	review         *appserversupervisor.ReviewTarget
	text           string
	images         appserversupervisor.InlineImages
}
