package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

var errReviewRequest = errors.New("invalid review request")

// The start frame is already valid JSON. Review uses a closed subset of the
// envelope so aliases and duplicate keys cannot override the reviewed scope.
func decodeReview(line []byte, request inputMessage) (appserversupervisor.ReviewTarget, error) {
	var target appserversupervisor.ReviewTarget
	if !request.ReadOnly || request.Operation != "start" {
		return target, errReviewRequest
	}
	fields, err := uniqueRequestFields(line)
	if err != nil {
		return target, err
	}
	for key := range fields {
		switch key {
		case "v", "op", "read_only", "prompt", "state_dir", "model", "reasoning", "thread", "review", "fork_thread", "fork_attempt":
		default:
			return target, errReviewRequest
		}
	}
	scope, err := uniqueRequestFields(request.Review)
	if err != nil {
		return target, err
	}
	// A detached review must name a verified parent and a unique recovery
	// attempt. Reject mixed routes instead of falling back to inline review.
	if request.ForkThread != nil {
		var delivery string
		if fields["thread"] != nil || json.Unmarshal(scope["delivery"], &delivery) != nil || delivery != "detached" {
			return target, errReviewRequest
		}
		if _, err := request.forkParentID(); err != nil {
			return target, errReviewRequest
		}
		if attempt, err := request.forkAttemptID(); err != nil || attempt == "" {
			return target, errReviewRequest
		}
		delete(scope, "delivery")
	} else if request.ForkAttempt != nil {
		return target, errReviewRequest
	}
	destinations := map[string]*string{
		"type":         &target.Type,
		"branch":       &target.Branch,
		"sha":          &target.SHA,
		"instructions": &target.Instructions,
	}
	for key, raw := range scope {
		destination := destinations[key]
		if destination == nil || json.Unmarshal(raw, destination) != nil || *destination == "" {
			return target, errReviewRequest
		}
	}
	return target, target.Validate()
}

// A branch comparison outside a checkout can receive a review/start reply
// but no terminal event. Refuse Git-specific targets before claiming the
// thread when there is no checkout. Codex still resolves the actual ref.
func reviewWorkspaceAvailable(workspace string, target *appserversupervisor.ReviewTarget) bool {
	if target == nil || (target.Type != "baseBranch" && target.Type != "commit") {
		return true
	}
	for {
		marker, err := os.Stat(filepath.Join(workspace, ".git"))
		if err == nil {
			if marker.IsDir() {
				head, err := os.Stat(filepath.Join(workspace, ".git", "HEAD"))
				return err == nil && head.Mode().IsRegular() && head.Size() > 0
			}
			return marker.Mode().IsRegular() && marker.Size() > 0
		}
		parent := filepath.Dir(workspace)
		if parent == workspace || !os.IsNotExist(err) {
			return false
		}
		workspace = parent
	}
}
