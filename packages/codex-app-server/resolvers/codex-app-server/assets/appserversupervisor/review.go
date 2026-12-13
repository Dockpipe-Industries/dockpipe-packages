package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	maxReviewBranchBytes       = 128
	maxReviewInstructionsBytes = 8192

	reviewEnterItem = "enteredReviewMode"
	reviewExitItem  = "exitedReviewMode"

	// Codex 0.144.1 projects a missing review output as this text, even
	// when the parent turn status is completed.
	reviewMissingResult = "Reviewer failed to output a response."
)

var (
	reviewBranchComponent = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*$`)
	reviewCommitSHA       = regexp.MustCompile(`^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)
)

// ReviewTarget describes one native inline review scope. Exactly one target
// variant is allowed, and its input is never included in supervisor stores.
type ReviewTarget struct {
	Type         string `json:"type"`
	Branch       string `json:"branch,omitempty"`
	SHA          string `json:"sha,omitempty"`
	Instructions string `json:"instructions,omitempty"`
}

// Validate checks the explicit target against the supported review variants.
func (target ReviewTarget) Validate() error {
	switch target.Type {
	case "uncommittedChanges":
		if target.Branch == "" && target.SHA == "" && target.Instructions == "" {
			return nil
		}
	case "baseBranch":
		if target.SHA == "" && target.Instructions == "" && validReviewBranch(target.Branch) {
			return nil
		}
	case "commit":
		if target.Branch == "" && target.Instructions == "" && reviewCommitSHA.MatchString(target.SHA) {
			return nil
		}
	case "custom":
		if target.Branch == "" && target.SHA == "" && validReviewInstructions(target.Instructions) {
			return nil
		}
	}
	return errors.New("invalid native review target")
}

func validReviewBranch(branch string) bool {
	if len(branch) > maxReviewBranchBytes || branch == "HEAD" || strings.Contains(branch, "..") {
		return false
	}
	for _, component := range strings.Split(branch, "/") {
		if !reviewBranchComponent.MatchString(component) || strings.HasSuffix(component, ".lock") || strings.HasSuffix(component, ".") {
			return false
		}
	}
	return true
}

func validReviewInstructions(instructions string) bool {
	if len(instructions) > maxReviewInstructionsBytes || !utf8.ValidString(instructions) || strings.TrimSpace(instructions) == "" {
		return false
	}
	for _, value := range instructions {
		if value != '\n' && value != '\t' && !unicode.IsPrint(value) {
			return false
		}
	}
	return true
}

func hasReviewResult(text string) bool {
	result := strings.TrimSpace(text)
	return result != "" && result != reviewMissingResult
}

type reviewStage uint8

const (
	noReview reviewStage = iota
	reviewPending
	reviewEntered
	reviewExited
)

// StartReviewWithClaim dispatches one inline review on the current read-only
// thread. A rejected beforeWrite claim prevents the native request from being
// written. The resulting turn supports interruption and cannot be steered.
func (s *Supervisor) StartReviewWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	target ReviewTarget,
	beforeWrite func() error,
) (LifecycleReference, error) {
	if target.Validate() != nil {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	if !s.initialization.Review || policy.Sandbox != providerSandboxReadOnly {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	return s.startTurn(ctx, reference, policy, turnStartInput{review: &target}, beforeWrite)
}

// assignReviewInterruptLocked accepts Codex's interrupt ID only at the
// ordered native start immediately after the correlated review entry.
func (s *Supervisor) assignReviewInterruptLocked(params eventParams) DisconnectReason {
	if params.ThreadID != s.lifecycle.threadID || !validID(params.Turn.ID) {
		return DisconnectCorrelationMismatch
	}
	if !s.lifecycle.active || s.lifecycle.review != reviewEntered || s.lifecycle.reviewInterruptReady == nil ||
		s.lifecycle.turnNotified || s.lifecycle.itemID != "" {
		return DisconnectEventOrdering
	}
	s.lifecycle.reviewInterruptID = params.Turn.ID
	close(s.lifecycle.reviewInterruptReady)
	s.lifecycle.reviewInterruptReady = nil
	return ""
}

// clearReview releases any Stop waiting for Codex's separate interrupt ID.
// The caller holds the supervisor state lock.
func (state *lifecycleState) clearReview() {
	state.review = noReview
	state.reviewInterruptID = ""
	if state.reviewInterruptReady != nil {
		close(state.reviewInterruptReady)
		state.reviewInterruptReady = nil
	}
}

func projectReviewStart(result json.RawMessage) (string, string, bool, DisconnectReason) {
	fields, ok := objectFields(result, "reviewThreadId", "turn")
	if !ok || !nestedObjectFields(fields["turn"], "id", "status", "items", "itemsView", "error", "startedAt", "completedAt", "durationMs") {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	var threadID string
	if json.Unmarshal(fields["reviewThreadId"], &threadID) != nil || !validID(threadID) {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	_, turnID, _, reason := projectTurn(result)
	return threadID, turnID, false, reason
}
