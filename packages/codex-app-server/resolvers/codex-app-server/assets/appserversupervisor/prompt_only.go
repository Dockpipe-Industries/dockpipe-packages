package appserversupervisor

import (
	"encoding/json"
	"errors"
	"os"
	"regexp"
	"slices"
	"strings"
)

// A prompt-only consumer has already supplied its snapshot. Disable local
// commands even when the ordinary read-only sandbox would allow reads.
func readOnlyFeatures() []string {
	if os.Getenv("DOCKPIPE_AGENTS_PROMPT_ONLY") == "1" {
		return slices.Concat(readOnlyDisabledFeatures, []string{"shell_tool", "unified_exec", "shell_snapshot"})
	}

	return readOnlyDisabledFeatures
}

var serverName = regexp.MustCompile("^[A-Za-z0-9_-]{1,128}$")

// Empty TOML maps can merge with earlier layers. Only permit additional
// restrictions and always verify the effective config before starting a turn.
func restrictPromptServers(args []string) ([]string, error) {
	names := os.Getenv("DOCKPIPE_AGENTS_DISABLE_MCP")
	if os.Getenv("DOCKPIPE_AGENTS_PROMPT_ONLY") != "1" || names == "" {
		return args, nil
	}

	if len(names) > 4096 {
		return nil, errors.New("too many MCP server names")
	}

	for _, name := range strings.Split(names, ",") {
		if !serverName.MatchString(name) {
			return nil, errors.New("invalid MCP server name")
		}

		args = append(args, "-c", "mcp_servers."+name+".enabled=false")
	}

	return args, nil
}

// A one-shot review must not create a resumable conversation.
func promptOnlyReview() bool {
	return os.Getenv("DOCKPIPE_AGENTS_PROMPT_ONLY") == "1"
}

func ephemeralReviewRequested() bool {
	return os.Getenv("DOCKPIPE_REVIEW_EPHEMERAL") == "1"
}

func confirmedEphemeral(result json.RawMessage) bool {
	var response struct {
		Thread json.RawMessage `json:"thread"`
	}
	if !uniqueJSONObjectKeys(result, "thread") || json.Unmarshal(result, &response) != nil ||
		!uniqueJSONObjectKeys(response.Thread, "ephemeral") {
		return false
	}

	var thread struct {
		Ephemeral bool `json:"ephemeral"`
	}

	return json.Unmarshal(response.Thread, &thread) == nil && thread.Ephemeral
}
