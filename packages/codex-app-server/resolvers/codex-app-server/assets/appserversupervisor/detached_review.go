package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

// DetachedReviewLauncher pins the settings that Codex copies from the server
// instead of the parent thread when it creates a detached reviewer.
func DetachedReviewLauncher(executable string, policy LifecyclePolicy) (HostLauncher, error) {
	launcher := HostLauncher{
		Executable:     executable,
		Args:           []string{"app-server", "--stdio"},
		ReadOnly:       true,
		StableWire:     true,
		detachedReview: &policy,
	}
	if err := launcher.validateLaunch(); err != nil {
		return HostLauncher{}, err
	}
	return launcher, nil
}

// Only a launcher that pinned the server process to this policy can start a
// detached review. The native config check below also verifies effective values.
type detachedReviewProcess interface {
	pinnedDetachedReview(LifecyclePolicy) bool
}

func (l HostLauncher) pinnedDetachedReview(policy LifecyclePolicy) bool {
	return l.detachedReview != nil && l.detachedReview.key() == policy.key()
}

func detachedReviewOptions(policy LifecyclePolicy) []string {
	return []string{
		"-c", "model_provider=" + strconv.Quote(policy.ModelProvider),
		"-c", "model=" + strconv.Quote(policy.Model),
		"-c", "review_model=" + strconv.Quote(policy.Model),
		"-c", "model_reasoning_effort=" + strconv.Quote(policy.ReasoningEffort),
	}
}

func matchesDetachedReviewConfig(raw json.RawMessage, policy LifecyclePolicy) bool {
	var response struct {
		Config json.RawMessage `json:"config"`
	}
	var config struct {
		Model       string `json:"model"`
		Provider    string `json:"model_provider"`
		ReviewModel string `json:"review_model"`
		Effort      string `json:"model_reasoning_effort"`
	}
	if !uniqueJSONObjectKeys(raw, "config") || json.Unmarshal(raw, &response) != nil ||
		!uniqueJSONObjectKeys(response.Config, "model", "model_provider", "review_model", "model_reasoning_effort",
			"approval_policy", "sandbox_mode", "web_search", "features", "mcp_servers") ||
		json.Unmarshal(response.Config, &config) != nil {
		return false
	}
	return config.Provider == policy.ModelProvider && config.Model == policy.Model &&
		config.ReviewModel == policy.Model && config.Effort == policy.ReasoningEffort
}

// StartDetachedReviewWithClaim requires a fresh supervisor and separate child
// evidence. The caller holds the read-only parent's idle reservation through
// dispatch. The parent is never adopted as this supervisor's session.
func (s *Supervisor) StartDetachedReviewWithClaim(ctx context.Context, parent providersession.RecoveryRequest,
	policy LifecyclePolicy, target ReviewTarget, beforeWrite func() error,
) (LifecycleReference, error) {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	launcher, pinned := s.launcher.(detachedReviewProcess)
	if !pinned || !launcher.pinnedDetachedReview(policy) || !s.initialization.Review || !s.initialization.StableWire ||
		policy.Sandbox != providerSandboxReadOnly ||
		parent.Validate() != nil || !validID(parent.Session.SessionID) || target.Validate() != nil || beforeWrite == nil {
		return LifecycleReference{}, ErrForkRejected
	}
	if !s.lifecycleMu.LockContext(ctx) {
		return LifecycleReference{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	policy = resolved.policy
	s.mu.RLock()
	client := s.client
	ready := s.ownsLifecycleClientLocked(client) && s.lifecycle.threadID == "" && s.lifecycle.detachedParent == "" &&
		s.session.Provider == parent.Session.Provider && s.session != parent.Session && s.recoveryEvidence != parent.RecoveryEvidence
	s.mu.RUnlock()
	if !ready || !s.verifyForkParentEvidence(ctx, parent, policy) {
		return LifecycleReference{}, errors.Join(ErrForkRejected, ctx.Err())
	}
	parentID := parent.Session.SessionID
	if err := s.verifyNativeForkParent(ctx, client, policy.Workspace, parentID); err != nil {
		return LifecycleReference{}, errors.Join(ErrForkRejected, err)
	}
	if err := s.checkReadOnlyConfig(ctx, policy.Workspace, &policy); err != nil {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectUnsafeConfiguration)
	}

	s.mu.Lock()
	if !s.ownsLifecycleClientLocked(client) {
		s.mu.Unlock()
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	s.lifecycle.detachedParent = parentID
	s.mu.Unlock()
	params := policy.stableThreadParams()
	params["threadId"] = parentID
	result, err := s.lifecycleRequest(ctx, client, "thread/resume", params)
	if err != nil {
		s.fail(client.failureReason())
		return LifecycleReference{}, errors.Join(ErrForkRejected, err)
	}
	if containsModelReroute(result) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectModelRerouted)
	}
	if reason := checkStableThreadPolicy(result, policy, parentID, true); reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	s.mu.Lock()
	if !s.ownsLifecycleClientLocked(client) {
		s.mu.Unlock()
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	s.lifecycle.startPending = true
	s.lifecycle.readOnly = true
	s.lifecycle.policyKey = policy.key()
	s.lifecycle.selectedPolicyKey = resolved.key
	onWritten := s.turnWrittenSink
	s.mu.Unlock()

	input := turnStartInput{review: &target, detached: true}
	return s.dispatchTurn(ctx, client, parentID, policy, input, beforeWrite, onWritten, started)
}
