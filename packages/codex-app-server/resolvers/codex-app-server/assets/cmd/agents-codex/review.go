package main

import (
	"bytes"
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
	fields, err := reviewFields(line)
	if err != nil {
		return target, err
	}
	for key := range fields {
		switch key {
		case "v", "op", "read_only", "prompt", "state_dir", "model", "reasoning", "thread", "review":
		default:
			return target, errReviewRequest
		}
	}
	scope, err := reviewFields(request.Review)
	if err != nil {
		return target, err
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

func reviewFields(raw []byte) (map[string]json.RawMessage, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return nil, errReviewRequest
	}
	fields := make(map[string]json.RawMessage)
	for decoder.More() {
		token, err := decoder.Token()
		key, ok := token.(string)
		if err != nil || !ok || fields[key] != nil {
			return nil, errReviewRequest
		}
		var value json.RawMessage
		if decoder.Decode(&value) != nil || bytes.Equal(value, []byte("null")) {
			return nil, errReviewRequest
		}
		fields[key] = value
	}
	return fields, nil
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
