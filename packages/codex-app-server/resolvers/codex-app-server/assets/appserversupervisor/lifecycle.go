package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

// LifecyclePolicy is the caller's exact native-turn policy for every lifecycle
// operation. Model and reasoning must match the already selected effective
// policy; the remaining provider-private values must match a retained mapping.
// It deliberately has no full-access, shell, fallback, or network-enabled
// mode. AutoReview is an explicit caller assertion that must match the one
// retained native automatic-review mapping; it never changes sandbox policy.
type LifecyclePolicy struct {
	Workspace        string
	WritableRoots    []string
	Sandbox          string
	NetworkEnabled   bool
	ApprovalPolicy   string
	Reviewer         string
	Model            string
	ReasoningEffort  string
	ModelProvider    string
	FullAccess       bool
	AllowShell       bool
	AutoReview       bool
	FallbackModel    string
	FallbackProvider string
}

// LifecycleReference is the narrow package-facing result of a lifecycle
// operation. Provider thread and turn identifiers are represented only by
// the neutral SessionRef and Correlation fields.
type LifecycleReference struct {
	Session     providersession.SessionRef
	Correlation providersession.Correlation
}

// InputReference is an opaque, bounded reference. CAS-05 never accepts or
// retains prompt text; a later adapter is responsible for resolving a ref.
type InputReference string

const maxTransientPromptBytes = 256 * 1024

var (
	ErrLifecycleUnavailable = errors.New("app server lifecycle is unavailable")
	ErrLifecycleRejected    = errors.New("app server lifecycle request was rejected")
	identifierPattern       = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)
)

// lifecycleGate serializes operations that change provider lifecycle state.
// Context-aware callers can leave the queue without interrupting its owner.
type lifecycleGate struct {
	regular   lifecycleSlot
	interrupt lifecycleSlot
}

func (g *lifecycleGate) Lock() {
	g.LockContext(context.Background())
}

func (g *lifecycleGate) LockContext(ctx context.Context) bool {
	if !g.regular.LockContext(ctx) {
		return false
	}
	if !g.interrupt.LockContext(ctx) {
		g.regular.Unlock()
		return false
	}
	return true
}

func (g *lifecycleGate) Unlock() {
	g.interrupt.Unlock()
	g.regular.Unlock()
}

type lifecycleSlot struct {
	once sync.Once
	held chan struct{}
}

func (g *lifecycleSlot) LockContext(ctx context.Context) bool {
	g.once.Do(func() {
		g.held = make(chan struct{}, 1)
	})
	select {
	case g.held <- struct{}{}:
		if ctx.Err() == nil {
			return true
		}
		g.Unlock()
		return false
	case <-ctx.Done():
		return false
	}
}

func (g *lifecycleSlot) Unlock() {
	<-g.held
}

type lifecycleState struct {
	threadID               string
	lastFinishedTurn       string
	goalProgressTurn       string
	goalProgressStatus     string
	compactionNoticeTurn   string
	restoredUsageTurn      string
	restoredEstimate       uint64
	manualCompaction       compactionStage
	compactionWait         *compactionWait
	copiedUsageTurns       map[string]bool
	turnID                 string
	itemID                 string
	itemType               string
	mcpServer              string
	mcpTool                string
	itemChanges            []providerFileChange
	idlePublishing         chan struct{}
	deferredIdle           bool
	earlyNotifications     []earlyNotification
	earlyNotificationBytes int
	itemStreamed           bool
	commandProcess         string
	commandWaiting         bool
	commandEndedWithCR     bool
	commandReported        bool
	active                 bool
	steerable              bool
	threadNotified         bool
	structuredReview       bool
	pendingReasoning       string
	turnNotified           bool
	threadStatus           string
	warningNotified        bool
	modelBuffering         bool
	modelVerificationShown bool
	autoReviews            map[string]autoReviewState
	errorCount             uint8
	lastErrorLabel         string
	tokenTotal             uint64
	policyKey              [sha256.Size]byte
	selectedPolicyKey      [sha256.Size]byte
	declaredRoots          map[string]bool
	pending                *pendingRequest
	cancellation           *pendingCancellation
	withdrawnQuestionID    *uint64
	requestCounter         uint64
	startPending           bool
	review                 reviewStage
	detachedParent         string
	reviewInterruptID      string
	reviewInterruptReady   chan struct{}
	readOnly               bool
	readOnlyWorkspace      string
}

func (p LifecyclePolicy) validate() error {
	workspace, workspaceOK := boundedLocalPath(p.Workspace)
	baselineReview := p.ApprovalPolicy == providerApprovalPolicyUntrusted && p.Reviewer == providerApprovalsReviewerUser && !p.AutoReview
	readOnly := p.Sandbox == providerSandboxReadOnly && p.ApprovalPolicy == providerApprovalPolicyNever && p.Reviewer == providerApprovalsReviewerUser && !p.AutoReview
	nativeAutoReview := p.ApprovalPolicy == providerApprovalPolicyUntrusted && p.Reviewer == providerApprovalsReviewerAuto && p.AutoReview
	if !workspaceOK || (p.Sandbox != providerSandboxWorkspaceWrite && !readOnly) || p.NetworkEnabled || (!baselineReview && !nativeAutoReview && !readOnly) || !validID(p.Model) || !validID(p.ReasoningEffort) || p.ModelProvider != "openai" || p.FullAccess || p.AllowShell || strings.TrimSpace(p.FallbackModel) != "" || strings.TrimSpace(p.FallbackProvider) != "" || len(p.WritableRoots) > maxLifecycleRoots {
		return errors.New("native-turn policy is not permitted")
	}
	if readOnly {
		if len(p.WritableRoots) != 0 {
			return errors.New("read-only policy cannot declare writable roots")
		}
		return nil
	}
	seen, containsWorkspace := map[string]bool{}, false
	for _, root := range p.WritableRoots {
		root, rootOK := boundedLocalPath(root)
		if !rootOK || !containedPath(workspace, root) {
			return errors.New("writable roots must be declared absolute paths")
		}
		if seen[root] {
			return errors.New("writable roots must be unique")
		}
		seen[root] = true
		containsWorkspace = containsWorkspace || root == workspace
	}
	if len(seen) == 0 || !containsWorkspace {
		return errors.New("workspace must be an explicitly declared writable root")
	}
	return nil
}

func (p LifecyclePolicy) params() map[string]any {
	roots := append([]string(nil), p.WritableRoots...)
	return map[string]any{
		"cwd": p.Workspace, "sandbox": p.Sandbox,
		"sandboxPolicy":  map[string]any{"type": "workspaceWrite", "writableRoots": roots, "networkAccess": false},
		"approvalPolicy": p.ApprovalPolicy, "approvalsReviewer": p.Reviewer,
		"model": p.Model, "modelProvider": p.ModelProvider, "effort": p.ReasoningEffort,
	}
}

func (p LifecyclePolicy) key() [sha256.Size]byte {
	values := append([]string{p.Workspace, p.Sandbox, p.ApprovalPolicy, p.Reviewer, p.Model, p.ReasoningEffort, p.ModelProvider}, p.WritableRoots...)
	return sha256.Sum256([]byte(strings.Join(values, "\x00")))
}

type resolvedLifecyclePolicy struct {
	policy LifecyclePolicy
	key    [sha256.Size]byte
}

// resolveLifecyclePolicy revalidates every pinned CAS-14 catalog and the exact
// effective snapshot immediately before lifecycle use. The model/list values
// are already provider-private wire values. Native policy values are usable
// only when their validated advertisement retained the exact known mapping.
// Capability enablement remains blocked until an exact package-owned provider
// mapping exists; the zero-enabled baseline adds no provider authority.
func (s *Supervisor) resolveLifecyclePolicy(caller LifecyclePolicy) (resolvedLifecyclePolicy, DisconnectReason) {
	if err := caller.validate(); err != nil {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}

	s.mu.RLock()
	complete := s.ownsLifecycleClientLocked(s.client) && s.modelCatalog != nil && s.nativePolicyCatalog != nil && s.capabilityCatalog != nil && s.effectivePolicy != nil && s.nativePoliciesSelected && s.capabilitiesSelected
	if !complete {
		s.mu.RUnlock()
		return resolvedLifecyclePolicy{}, DisconnectLifecycleRejected
	}
	modelCatalog := cloneModelReasoningCatalog(*s.modelCatalog)
	nativeCatalog := cloneNativePolicyCatalog(*s.nativePolicyCatalog)
	capabilityCatalog := cloneCapabilityCatalog(*s.capabilityCatalog)
	effective := cloneEffectivePolicy(*s.effectivePolicy)
	readOnlyWorkspace := s.lifecycle.readOnlyWorkspace
	s.mu.RUnlock()

	if err := modelCatalog.Validate(); err != nil || modelCatalogReference(modelCatalog.Options) != modelCatalog.CatalogRef {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	projectedNative, reason := projectNativePolicyCatalog(NativePolicyAdvertisement{Approval: nativeCatalog.Approval, Sandbox: nativeCatalog.Sandbox})
	if reason != "" {
		return resolvedLifecyclePolicy{}, reason
	}
	if !sameNativePolicyCatalog(projectedNative, nativeCatalog) {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	projectedCapabilities, reason := projectCapabilityCatalog(CapabilityAdvertisement{Capabilities: capabilityCatalog.Capabilities})
	if reason != "" {
		return resolvedLifecyclePolicy{}, reason
	}
	if !sameCapabilityCatalog(projectedCapabilities, capabilityCatalog) || effective.Validate(modelCatalog) != nil {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}

	approval, approvalOK := advertisedApprovalPolicy(nativeCatalog, effective.Approval.SelectedRef)
	sandbox, sandboxOK := advertisedSandboxPolicy(nativeCatalog, effective.Sandbox.SelectedRef)
	if !approvalOK || !sandboxOK || effective.Approval.EffectiveRef != approval.PolicyRef || effective.Approval.AuthorityExpanding != approval.AuthorityExpanding || effective.Approval.SessionConfirmed != approval.AuthorityExpanding || effective.Sandbox.EffectiveRef != sandbox.PolicyRef || effective.Sandbox.AuthorityExpanding != sandbox.AuthorityExpanding || effective.Sandbox.SessionConfirmed != sandbox.AuthorityExpanding {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	baselineApproval := approval.PolicyRef == humanReviewPolicyRef && approval.providerPolicy == providerApprovalPolicyUntrusted && approval.providerReviewer == providerApprovalsReviewerUser && !approval.AuthorityExpanding
	nativeAutoApproval := approval.PolicyRef == nativeAutoReviewPolicyRef && approval.providerPolicy == providerApprovalPolicyUntrusted && approval.providerReviewer == providerApprovalsReviewerAuto && approval.AuthorityExpanding
	baselineSandbox := sandbox.providerSandbox == providerSandboxWorkspaceWrite && sandbox.providerSandboxType == providerSandboxTypeWorkspaceWrite
	readOnly := s.initialization.StableWire && sandbox.providerSandbox == providerSandboxReadOnly && sandbox.providerSandboxType == "readOnly" &&
		approval.PolicyRef == approvalNeverPolicyRef && approval.providerPolicy == providerApprovalPolicyNever && approval.providerReviewer == providerApprovalsReviewerUser && !approval.AuthorityExpanding
	if readOnly && caller.Workspace != readOnlyWorkspace {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	if !readOnly && ((!baselineApproval && !nativeAutoApproval) || !baselineSandbox) {
		return resolvedLifecyclePolicy{}, DisconnectUnsupportedCapability
	}

	if len(effective.Capabilities) != len(capabilityCatalog.Capabilities) {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	for _, option := range capabilityCatalog.Capabilities {
		record, found := effectiveCapability(effective, option.CapabilityRef)
		if !found || record.Supported != option.Supported || record.AuthorityExpanding != option.AuthorityExpanding || record.Experimental != option.Experimental {
			return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
		}
		if record.UserEnabled {
			return resolvedLifecyclePolicy{}, DisconnectUnsupportedCapability
		}
	}

	if caller.Model != effective.EffectiveModelRef || caller.ReasoningEffort != effective.EffectiveReasoningRef || caller.ApprovalPolicy != approval.providerPolicy || caller.Reviewer != approval.providerReviewer || caller.AutoReview != nativeAutoApproval || caller.Sandbox != sandbox.providerSandbox {
		return resolvedLifecyclePolicy{}, DisconnectPolicyMismatch
	}
	return resolvedLifecyclePolicy{policy: caller, key: selectedLifecyclePolicyKey(caller, modelCatalog.CatalogRef, nativeCatalog.CatalogRef, capabilityCatalog.CatalogRef, effective)}, ""
}

func effectiveCapability(policy providersession.EffectivePolicySnapshot, ref string) (providersession.CapabilityRecord, bool) {
	for _, record := range policy.Capabilities {
		if record.CapabilityRef == ref {
			return record, true
		}
	}
	return providersession.CapabilityRecord{}, false
}

func selectedLifecyclePolicyKey(policy LifecyclePolicy, modelCatalogRef, nativeCatalogRef, capabilityCatalogRef string, effective providersession.EffectivePolicySnapshot) [sha256.Size]byte {
	hash := sha256.New()
	base := policy.key()
	_, _ = hash.Write(base[:])
	for _, value := range []string{modelCatalogRef, nativeCatalogRef, capabilityCatalogRef, effective.Selection.CatalogRef, effective.Selection.ModelRef, effective.Selection.ReasoningRef, effective.EffectiveModelRef, effective.EffectiveReasoningRef, effective.Approval.SelectedRef, effective.Approval.EffectiveRef, effective.Sandbox.SelectedRef, effective.Sandbox.EffectiveRef} {
		_, _ = hash.Write([]byte(value))
		_, _ = hash.Write([]byte{0})
	}
	_, _ = hash.Write([]byte{boolByte(effective.Approval.AuthorityExpanding), boolByte(effective.Approval.SessionConfirmed), boolByte(effective.Sandbox.AuthorityExpanding), boolByte(effective.Sandbox.SessionConfirmed)})
	for _, capability := range effective.Capabilities {
		_, _ = hash.Write([]byte(capability.CapabilityRef))
		_, _ = hash.Write([]byte{0, boolByte(capability.Supported), boolByte(capability.UserEnabled), boolByte(capability.AuthorityExpanding), boolByte(capability.Experimental), boolByte(capability.SessionConfirmed)})
	}
	var result [sha256.Size]byte
	copy(result[:], hash.Sum(nil))
	return result
}

func boolByte(value bool) byte {
	if value {
		return 1
	}
	return 0
}

func (r LifecycleReference) Validate() error {
	if err := validateSupervisorSession(r.Session); err != nil || !identifierPattern.MatchString(r.Correlation.ProcessIncarnationID) || !identifierPattern.MatchString(r.Correlation.ConnectionID) || r.Correlation.SessionID != r.Session.SessionID || !identifierPattern.MatchString(r.Correlation.SessionID) {
		return errors.New("complete lifecycle session correlation is required")
	}
	if r.Correlation.InteractionID != "" && !identifierPattern.MatchString(r.Correlation.InteractionID) {
		return errors.New("lifecycle interaction correlation is invalid")
	}
	return nil
}

func (r LifecycleReference) validThread(session providersession.SessionRef, processRef, connectionRef string) bool {
	return r.Session == session && r.Correlation.ProcessIncarnationID == processRef && r.Correlation.ConnectionID == connectionRef && r.Correlation.SessionID == session.SessionID && r.Correlation.InteractionID == "" && r.Correlation.ActivityID == "" && r.Correlation.RequestID == "" && r.Correlation.DecisionID == ""
}

func (r LifecycleReference) validTurn(session providersession.SessionRef, processRef, connectionRef, turnID string) bool {
	return r.Session == session && r.Correlation.ProcessIncarnationID == processRef && r.Correlation.ConnectionID == connectionRef && r.Correlation.SessionID == session.SessionID && r.Correlation.InteractionID == turnID && r.Correlation.ActivityID == "" && r.Correlation.RequestID == "" && r.Correlation.DecisionID == ""
}

func (s *Supervisor) lifecycleReference(turnID string) LifecycleReference {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.lifecycleReferenceLocked(turnID)
}

func (s *Supervisor) lifecycleReferenceLocked(turnID string) LifecycleReference {
	return LifecycleReference{Session: s.session, Correlation: providersession.Correlation{ProcessIncarnationID: s.processRef, ConnectionID: s.connectionRef, SessionID: s.session.SessionID, InteractionID: turnID}}
}

func (s *Supervisor) lifecycleReady() (*protocolClient, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.client, s.ownsLifecycleClientLocked(s.client)
}

// ownsLifecycleClientLocked checks the current connection while s.mu is held.
func (s *Supervisor) ownsLifecycleClientLocked(client *protocolClient) bool {
	if !s.started || !s.initialized || s.state == providersession.StateDisconnected || client == nil || s.client != client {
		return false
	}
	select {
	case <-client.done:
		return false
	default:
		return true
	}
}

func (s *Supervisor) ownsLifecycleClient(client *protocolClient) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.ownsLifecycleClientLocked(client)
}

func (s *Supervisor) rejectLifecycle(reason DisconnectReason) error {
	s.fail(reason)
	return ErrLifecycleRejected
}

func validateInputReference(input InputReference) error {
	if !identifierPattern.MatchString(string(input)) {
		return errors.New("input reference must be a bounded opaque identifier")
	}
	return nil
}

func inputParam(input InputReference) []any {
	// The reference is intentionally the only value transmitted here; no prompt
	// or command content is retained by the supervisor.
	return []any{map[string]any{"type": "text", "text": string(input)}}
}

// StartThread performs the first provider thread lifecycle operation after the
// CAS-04 initialization gate and returns only neutral references.
func (s *Supervisor) StartThread(ctx context.Context, policy LifecyclePolicy) (LifecycleReference, error) {
	return s.StartThreadForAttachments(ctx, policy, InlineImages{})
}

// StartThreadForAttachments requires the selected model to accept the prompt's
// attachments before creating the thread. The attachments are sent only when
// the caller starts the turn.
func (s *Supervisor) StartThreadForAttachments(ctx context.Context, policy LifecyclePolicy, images InlineImages) (LifecycleReference, error) {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.LockContext(ctx) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	defer s.lifecycleMu.Unlock()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	policy = resolved.policy
	s.mu.RLock()
	client := s.client
	ready := s.ownsLifecycleClientLocked(client) && s.lifecycle.threadID == ""
	acceptsImages := len(images.dataURLs) == 0 || s.supportsImageModelLocked(policy.Model)
	s.mu.RUnlock()
	if !ready {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	if !acceptsImages {
		return LifecycleReference{}, ErrImageModelUnsupported
	}
	params := policy.params()
	if s.initialization.StableWire {
		params = policy.stableThreadParams()
	}
	ephemeral := ephemeralReviewRequested()
	if ephemeral {
		if !promptOnlyReview() || !s.initialization.StableWire || policy.Sandbox != providerSandboxReadOnly {
			return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
		}
		params["ephemeral"] = true
	}
	applied := make(chan struct{})
	defer close(applied)
	result, err := s.lifecycleRequestOrdered(ctx, client, "thread/start", params, applied)
	if err != nil {
		if errors.Is(err, ErrClaimRejected) {
			return LifecycleReference{}, errors.Join(ErrLifecycleUnavailable, err)
		}
		s.fail(client.failureReason())
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	if ephemeral && !confirmedEphemeral(result) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	threadID, reason := projectThread(result)
	if s.initialization.StableWire && reason == "" {
		reason = checkStableThreadPolicy(result, policy, threadID, false)
	}
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	return s.adoptStartedThread(ctx, client, resolved, threadID, started)
}

// adoptStartedThread installs a validated newly created native thread and
// records its local lifecycle start before releasing the ordered RPC reader.
func (s *Supervisor) adoptStartedThread(ctx context.Context,
	client *protocolClient,
	resolved resolvedLifecyclePolicy,
	threadID string,
	started time.Time,
) (LifecycleReference, error) {
	policy := resolved.policy
	s.mu.Lock()
	if !s.ownsLifecycleClientLocked(client) || s.lifecycle.threadID != "" {
		s.mu.Unlock()
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	s.session = providersession.SessionRef{Provider: s.session.Provider, SessionID: threadID}
	if s.audit != nil {
		s.audit.updateSession(s.session)
	}
	s.lifecycle.threadID = threadID
	s.lifecycle.readOnly = policy.Sandbox == providerSandboxReadOnly
	if s.initialization.StableWire {
		s.lifecycle.threadStatus = "idle"
		s.lifecycle.threadNotified = true
	}
	s.lifecycle.policyKey = policy.key()
	s.lifecycle.selectedPolicyKey = resolved.key
	s.lifecycle.declaredRoots = map[string]bool{}
	for _, root := range policy.WritableRoots {
		s.lifecycle.declaredRoots[filepath.Clean(root)] = true
	}
	reference := s.lifecycleReferenceLocked("")
	s.mu.Unlock()
	if !s.auditOperationContext(ctx, "lifecycle", "accepted", "ready", "thread_started", reference.Correlation, started) || !s.ownsLifecycleClient(client) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	return reference, nil
}

// ReadThread verifies the active private thread still matches its neutral
// reference. It is not recovery and cannot proceed after a disconnect.
func (s *Supervisor) ReadThread(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy) (LifecycleReference, error) {
	return s.threadOperation(ctx, "thread/read", reference, policy)
}

// ResumeThread is the caller-requested provider lifecycle operation on the
// healthy private transport only; it is not a recovery mechanism.
func (s *Supervisor) ResumeThread(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy) (LifecycleReference, error) {
	return s.threadOperation(ctx, "thread/resume", reference, policy)
}

func (s *Supervisor) threadOperation(ctx context.Context, method string, reference LifecycleReference, policy LifecyclePolicy) (LifecycleReference, error) {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.LockContext(ctx) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	defer s.lifecycleMu.Unlock()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	policy = resolved.policy
	s.mu.RLock()
	client := s.client
	ready := s.ownsLifecycleClientLocked(client)
	current := s.lifecycleReferenceLocked("")
	threadID, selectedPolicyKey := s.lifecycle.threadID, s.lifecycle.selectedPolicyKey
	s.mu.RUnlock()
	if !ready || threadID == "" || reference != current {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	if selectedPolicyKey != resolved.key {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	params := policy.params()
	params["threadId"] = threadID
	params["includeTurns"] = false
	if s.initialization.StableWire {
		if method == "thread/resume" {
			params = policy.stableThreadParams()
			params["threadId"] = threadID
		} else {
			params = map[string]any{"threadId": threadID, "includeTurns": false}
		}
	}
	result, err := s.lifecycleRequest(ctx, client, method, params)
	if err != nil {
		if errors.Is(err, ErrClaimRejected) {
			return LifecycleReference{}, errors.Join(ErrLifecycleUnavailable, err)
		}
		s.fail(client.failureReason())
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	returnedThread, reason := projectThread(result)
	if reason != "" || returnedThread != threadID {
		if reason == "" {
			reason = DisconnectCorrelationMismatch
		}
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	if s.initialization.StableWire && method == "thread/resume" {
		if reason := checkStableThreadPolicy(result, policy, threadID, false); reason != "" {
			return LifecycleReference{}, s.rejectLifecycle(reason)
		}
	}
	if !s.ownsLifecycleClient(client) || !s.auditOperationContext(ctx, "lifecycle", "completed", "ready", "thread_checked", current.Correlation, started) || !s.ownsLifecycleClient(client) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	return current, nil
}

// TurnStartPending reports whether the supervisor still awaits a validated
// turn start reply. Once the turn ID is installed, publication and audit may
// still be in progress. Callers must await StartTurn before using the turn.
func (s *Supervisor) TurnStartPending() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.lifecycle.startPending
}

// StartTurn allows one active turn for the supervisor-owned thread. The input
// is deliberately an opaque reference rather than a retained prompt.
func (s *Supervisor) StartTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, input InputReference) (LifecycleReference, error) {
	if err := validateInputReference(input); err != nil {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	return s.startTurn(ctx, reference, policy, turnStartInput{items: inputParam(input)}, nil)
}

// StartPromptTurn is the first-consumer input seam. It transmits one bounded
// prompt directly to the private App Server transport and never retains it in
// supervisor state, provider-neutral events, audit, or recovery records.
func (s *Supervisor) StartPromptTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, prompt string) (LifecycleReference, error) {
	return s.StartPromptTurnWithClaim(ctx, reference, policy, prompt, nil)
}

// StartPromptTurnWithClaim invokes beforeWrite once immediately before the
// provider transport writes the request. A rejected claim prevents dispatch.
func (s *Supervisor) StartPromptTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt string,
	beforeWrite func() error,
) (LifecycleReference, error) {
	return s.StartPromptInputTurnWithClaim(ctx, reference, policy, PromptInput{Text: prompt}, beforeWrite)
}

// PromptInput is transient user input and is never written to adapter stores.
type PromptInput struct {
	Text  string
	Image InlineImage
}

type nativePromptInputItem struct {
	Type string `json:"type"`
	Text string `json:"text,omitempty"`
	URL  string `json:"url,omitempty"`
}

// StartPromptInputTurnWithClaim dispatches a bounded text prompt and optional
// image under the same policy and pre-write claim as a text-only turn.
func (s *Supervisor) StartPromptInputTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt PromptInput,
	beforeWrite func() error,
) (LifecycleReference, error) {
	var images InlineImages
	if prompt.Image.dataURL != "" {
		images.dataURLs = []string{prompt.Image.dataURL}
	}
	return s.StartPromptImagesTurnWithClaim(ctx, reference, policy, prompt.Text, images, beforeWrite)
}

// StartPromptImagesTurnWithClaim sends text followed by the validated images
// in attachment order, under the same policy and claim as a text-only turn.
func (s *Supervisor) StartPromptImagesTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt string,
	images InlineImages,
	beforeWrite func() error,
) (LifecycleReference, error) {
	if !validTransientPrompt(prompt) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	input := promptImageItems(prompt, images)
	return s.startTurn(ctx, reference, policy, turnStartInput{items: input, hasImage: len(images.dataURLs) != 0}, beforeWrite)
}

func promptImageItems(prompt string, images InlineImages) []any {
	input := make([]any, 0, len(images.dataURLs)+1)
	input = append(input, nativePromptInputItem{Type: "text", Text: prompt})
	for _, dataURL := range images.dataURLs {
		input = append(input, nativePromptInputItem{Type: "image", URL: dataURL})
	}
	return input
}

func validTransientPrompt(prompt string) bool {
	return strings.TrimSpace(prompt) != "" && len(prompt) <= maxTransientPromptBytes &&
		utf8.ValidString(prompt) && !strings.ContainsRune(prompt, '\x00')
}

// waitForIdlePublicationLocked prevents a start from invalidating a reserved
// idle snapshot. It releases the state lock while waiting and returns with
// the lock held, including after cancellation.
func (s *Supervisor) waitForIdlePublicationLocked(ctx context.Context) bool {
	for idleDone := s.lifecycle.idlePublishing; idleDone != nil; idleDone = s.lifecycle.idlePublishing {
		s.mu.Unlock()
		select {
		case <-idleDone:
		case <-ctx.Done():
		}
		s.mu.Lock()
		if ctx.Err() != nil {
			return false
		}
	}
	return ctx.Err() == nil
}

type turnStartInput struct {
	outputSchema   json.RawMessage
	fileReferences []string
	items          []any
	hasImage       bool
	review         *ReviewTarget
	compact        bool
	detached       bool
	skillIDs       []string
}

// startTurn shares the ordered transport, claim, and correlation boundaries
// for ordinary prompts and native inline reviews. Detached reviews join at dispatch.
func (s *Supervisor) startTurn(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	input turnStartInput,
	beforeWrite func() error,
) (LifecycleReference, error) {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.LockContext(ctx) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	defer s.lifecycleMu.Unlock()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	policy = resolved.policy
	for _, path := range input.fileReferences {
		regular, err := workspaceRegularFile(ctx, policy.Workspace, path)
		if ctx.Err() != nil {
			return LifecycleReference{}, ctx.Err()
		}
		if err != nil || !regular {
			return LifecycleReference{}, ErrFileReferenceUnavailable
		}
	}
	if input.compact != s.initialization.ManualCompaction || (!input.compact && len(input.items) == 0 && input.review == nil) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	s.mu.Lock()
	if !s.waitForIdlePublicationLocked(ctx) {
		s.mu.Unlock()
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	client := s.client
	threadID := s.lifecycle.threadID
	if !s.ownsLifecycleClientLocked(client) || threadID == "" || s.lifecycle.active || reference != s.lifecycleReferenceLocked("") {
		s.mu.Unlock()
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	if s.lifecycle.selectedPolicyKey != resolved.key {
		s.mu.Unlock()
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	if input.review != nil && !s.lifecycle.readOnly {
		s.mu.Unlock()
		return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	if input.hasImage && !s.supportsImageModelLocked(policy.Model) {
		s.mu.Unlock()
		return LifecycleReference{}, ErrImageModelUnsupported
	}
	if len(input.skillIDs) > 0 {
		s.mu.Unlock()
		skills, err := s.selectCurrentSkills(ctx, client, policy.Workspace, input.skillIDs)
		if err != nil {
			return LifecycleReference{}, err
		}
		for _, skill := range skills {
			input.items = append(input.items, skill)
		}
		s.mu.Lock()
		if !s.waitForIdlePublicationLocked(ctx) || !s.ownsLifecycleClientLocked(client) {
			s.mu.Unlock()
			return LifecycleReference{}, ErrLifecycleUnavailable
		}
		if threadID != s.lifecycle.threadID || s.lifecycle.active || reference != s.lifecycleReferenceLocked("") {
			s.mu.Unlock()
			return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
		}
		if s.lifecycle.selectedPolicyKey != resolved.key {
			s.mu.Unlock()
			return LifecycleReference{}, s.rejectLifecycle(DisconnectPolicyMismatch)
		}
	}
	s.lifecycle.startPending = true
	onWritten := s.turnWrittenSink
	s.mu.Unlock()
	return s.dispatchTurn(ctx, client, threadID, policy, input, beforeWrite, onWritten, started)
}

// dispatchTurn runs with lifecycleMu held and the start notification buffer armed.
func (s *Supervisor) dispatchTurn(ctx context.Context, client *protocolClient, threadID string,
	policy LifecyclePolicy, input turnStartInput, beforeWrite func() error, onWritten func(string), started time.Time,
) (LifecycleReference, error) {
	var params map[string]any
	method, projectReply := "turn/start", projectTurn
	if input.compact {
		method = "thread/compact/start"
		params = map[string]any{"threadId": threadID}
	} else if input.review != nil {
		method, projectReply = "review/start", projectReviewStart
		delivery := "inline"
		if input.detached {
			delivery = "detached"
		}
		params = map[string]any{"threadId": threadID, "delivery": delivery, "target": input.review}
	} else {
		params = policy.params()
		if s.initialization.StableWire {
			params = policy.stableTurnParams()
		}
		params["threadId"] = threadID
		params["input"] = input.items
		if input.outputSchema != nil {
			params["outputSchema"] = input.outputSchema
		}
	}
	applied := make(chan struct{})
	defer func() { close(applied) }()
	var writeHooks []func() error
	if beforeWrite != nil {
		writeHooks = append(writeHooks, beforeWrite)
	}
	// The start context already includes the lifecycle request deadline.
	// Publish the thread only after the complete write. The protocol reader
	// waits for applied and any pre-reply activity is still buffered.
	written := func() {
		if onWritten != nil && !input.detached {
			onWritten(threadID)
		}
	}
	result, err := client.requestWithWriteReceipt(ctx, method, params, applied, written, writeHooks...)
	if err != nil {
		claimRejected := errors.Is(err, ErrClaimRejected)
		var idleEvent providersession.Event
		var idleDone chan struct{}
		s.mu.Lock()
		if s.ownsLifecycleClientLocked(client) {
			s.lifecycle.startPending = false
			s.lifecycle.earlyNotifications = nil
			s.lifecycle.earlyNotificationBytes = 0
			if claimRejected {
				idleEvent, idleDone = s.reserveDeferredIdleLocked()
			}
		}
		s.mu.Unlock()
		if claimRejected {
			if idleDone != nil {
				go s.restoreDeferredIdle(idleEvent, idleDone)
			}
			return LifecycleReference{}, ErrClaimRejected
		}
		s.fail(client.failureReason())
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	var returnedThread, turnID string
	var steerable bool
	var reason DisconnectReason
	if input.compact {
		turnID, reason = s.compactionStart(ctx, client, result, &applied)
	} else {
		returnedThread, turnID, steerable, reason = projectReply(result)
	}
	if reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	if input.detached {
		if returnedThread == "" || returnedThread == threadID {
			return LifecycleReference{}, s.rejectLifecycle(DisconnectCorrelationMismatch)
		}
	} else if returnedThread != "" && returnedThread != threadID {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectCorrelationMismatch)
	}
	s.mu.Lock()
	if !s.ownsLifecycleClientLocked(client) {
		s.mu.Unlock()
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	if input.detached {
		if returnedThread == s.session.SessionID || s.lifecycle.detachedParent != threadID || s.lifecycle.threadID != "" {
			s.mu.Unlock()
			return LifecycleReference{}, s.rejectLifecycle(DisconnectCorrelationMismatch)
		}
		s.session.SessionID = returnedThread
		s.audit.updateSession(s.session)
		s.lifecycle.threadID = returnedThread
		s.lifecycle.threadStatus = "idle"
		s.lifecycle.threadNotified = true
		s.lifecycle.detachedParent = ""
	}
	s.lifecycle.deferredIdle = false
	s.lifecycle.lastFinishedTurn = ""
	s.lifecycle.withdrawnQuestionID = nil
	s.lifecycle.copiedUsageTurns = nil
	s.lifecycle.restoredUsageTurn = ""
	s.completedTurnText = ""
	s.completedTurnTextRef = providersession.Correlation{}
	s.lifecycle.turnID, s.lifecycle.itemID, s.lifecycle.active, s.lifecycle.steerable, s.lifecycle.startPending = turnID, "", true, steerable, false
	s.lifecycle.structuredReview = s.initialization.StableWire && input.outputSchema != nil
	s.lifecycle.pendingReasoning = ""
	s.lifecycle.turnNotified, s.lifecycle.warningNotified, s.lifecycle.errorCount, s.lifecycle.tokenTotal = false, false, 0, 0
	s.lifecycle.lastErrorLabel = ""
	s.lifecycle.autoReviews = nil
	s.lifecycle.modelBuffering = false
	s.lifecycle.modelVerificationShown = false
	if input.compact {
		s.lifecycle.manualCompaction = compactionPending
	}
	if input.review != nil {
		s.lifecycle.review = reviewPending
		s.lifecycle.reviewInterruptReady = make(chan struct{})
	}
	resultReference := s.lifecycleReferenceLocked(turnID)
	s.sequence++
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion,
		Sequence:        s.sequence,
		OccurredAt:      nowUTC(),
		Session:         s.session,
		Summary:         "turn_started",
	}
	operation, outcome := "event", "completed"
	if s.state == providersession.StateRunning {
		event.Kind, event.Correlation = providersession.EventProgress, resultReference.Correlation
	} else {
		s.state = providersession.StateRunning
		event.Kind, event.State = providersession.EventStateChanged, s.state
		operation, outcome = "lifecycle", "accepted"
	}
	s.mu.Unlock()
	if input.detached && onWritten != nil {
		onWritten(returnedThread)
	}
	if reason := s.publishOrderedContext(ctx, event, operation, outcome, "running", nil); reason != "" {
		s.fail(reason)
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	if !s.auditOperationContext(ctx, "lifecycle", "accepted", "running", "turn_started", resultReference.Correlation, started) || !s.ownsLifecycleClient(client) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	if reason := s.flushEarlyNotifications(ctx); reason != "" {
		return LifecycleReference{}, s.rejectLifecycle(reason)
	}
	if ctx.Err() != nil {
		s.fail(DisconnectRequestDeadline)
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	if !s.ownsLifecycleClient(client) {
		return LifecycleReference{}, ErrLifecycleUnavailable
	}
	return resultReference, nil
}

// restoreDeferredIdle completes the prior turn's event without extending the
// rejected start's caller deadline. The idle reservation excludes new starts.
func (s *Supervisor) restoreDeferredIdle(event providersession.Event, done chan struct{}) {
	ctx, cancel := context.WithTimeout(context.Background(), s.deadlines.Request)
	defer cancel()
	if reason := s.publishIdle(ctx, event, done); reason != "" {
		s.fail(reason)
	}
}

// SteerTurn is allowed only for the current active steerable turn.
func (s *Supervisor) SteerTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, input InputReference) error {
	if err := validateInputReference(input); err != nil {
		return s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	return s.steerTurn(ctx, reference, policy, inputParam(input), false)
}

// SteerPromptTurn steers the exact active turn with bounded transient text.
func (s *Supervisor) SteerPromptTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, text string) error {
	return s.SteerPromptImagesTurn(ctx, reference, policy, text, InlineImages{})
}

// SteerPromptImagesTurn targets the exact active turn. Attachment order and
// model eligibility follow the same rules as the initial prompt.
func (s *Supervisor) SteerPromptImagesTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, text string, images InlineImages) error {
	if !validTransientPrompt(text) {
		return s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	return s.steerTurn(ctx, reference, policy, promptImageItems(text, images), len(images.dataURLs) > 0)
}

func (s *Supervisor) steerTurn(ctx context.Context, reference LifecycleReference, policy LifecyclePolicy, input []any, hasImages bool) error {
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.LockContext(ctx) {
		return ErrLifecycleUnavailable
	}
	// A completed write fixes transport order. Once the steer is on the
	// wire, an interrupt for this exact turn can follow without waiting
	// for its response. Other lifecycle operations stay serialized.
	defer s.lifecycleMu.regular.Unlock()
	interruptHeld := true
	defer func() {
		if interruptHeld {
			s.lifecycleMu.interrupt.Unlock()
		}
	}()
	resolved, reason := s.resolveLifecyclePolicy(policy)
	if reason != "" {
		return s.rejectLifecycle(reason)
	}
	policy = resolved.policy
	s.mu.RLock()
	client := s.client
	// Stop may have won the gate while a steer was still queued.
	lastTurn := s.lifecycle.lastFinishedTurn
	finished := !s.lifecycle.active && lastTurn != "" && reference == s.lifecycleReferenceLocked(lastTurn)
	if finished || s.lifecycle.cancellation != nil {
		s.mu.RUnlock()
		return ErrLifecycleUnavailable
	}
	ready := s.ownsLifecycleClientLocked(client)
	acceptsImages := !hasImages || s.supportsImageModelLocked(policy.Model)
	turnID, active, steerable := s.lifecycle.turnID, s.lifecycle.active, s.lifecycle.steerable
	current, selectedPolicyKey := s.lifecycleReferenceLocked(turnID), s.lifecycle.selectedPolicyKey
	s.mu.RUnlock()
	if !ready || !active || !steerable || reference != current {
		return s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	if selectedPolicyKey != resolved.key {
		return s.rejectLifecycle(DisconnectPolicyMismatch)
	}
	if !acceptsImages {
		return ErrImageModelUnsupported
	}
	params := policy.params()
	params["threadId"], params["turnId"], params["input"] = current.Session.SessionID, turnID, input
	if s.initialization.StableWire {
		params = map[string]any{"threadId": current.Session.SessionID, "expectedTurnId": turnID, "input": input}
	}
	releaseInterrupt := func() {
		if s.initialization.StableWire {
			interruptHeld = false
			s.lifecycleMu.interrupt.Unlock()
		}
	}
	result, err := client.requestWithWriteReceipt(ctx, "turn/steer", params, nil, releaseInterrupt)
	if err != nil {
		if errors.Is(err, ErrSteerRejected) {
			return err
		}
		if errors.Is(err, ErrClaimRejected) {
			return errors.Join(ErrLifecycleUnavailable, err)
		}
		s.fail(client.failureReason())
		return ErrLifecycleUnavailable
	}
	returnedThread, returnedTurn, responseSteerable, reason := projectTurn(result)
	if s.initialization.StableWire {
		if reason == DisconnectModelRerouted {
			return s.rejectLifecycle(reason)
		}
		var response struct {
			TurnID string `json:"turnId"`
		}
		if json.Unmarshal(result, &response) != nil || !validID(response.TurnID) {
			return s.rejectLifecycle(DisconnectCorrelationMismatch)
		}
		returnedThread, returnedTurn, responseSteerable, reason = current.Session.SessionID, response.TurnID, true, ""
	}
	if reason != "" || returnedThread != current.Session.SessionID || returnedTurn != turnID || !responseSteerable {
		if reason == "" {
			reason = DisconnectCorrelationMismatch
		}
		return s.rejectLifecycle(reason)
	}
	if !s.ownsLifecycleClient(client) || !s.auditOperationContext(ctx, "lifecycle", "delivered", "running", "turn_steered", reference.Correlation, started) || !s.ownsLifecycleClient(client) {
		return ErrLifecycleUnavailable
	}
	return nil
}

func (s *Supervisor) lifecycleRequest(parent context.Context, client *protocolClient, method string, params map[string]any) (json.RawMessage, error) {
	return s.lifecycleRequestOrdered(parent, client, method, params, nil)
}

func (s *Supervisor) lifecycleRequestOrdered(parent context.Context,
	client *protocolClient,
	method string,
	params map[string]any,
	applied <-chan struct{},
	beforeWrite ...func() error,
) (json.RawMessage, error) {
	ctx, cancel := context.WithTimeout(parent, s.deadlines.Request)
	defer cancel()
	return client.requestOrdered(ctx, method, params, applied, beforeWrite...)
}

type threadResponse struct {
	Thread struct {
		ID string `json:"id"`
	} `json:"thread"`
}
type turnResponse struct {
	Thread struct {
		ID string `json:"id"`
	} `json:"thread"`
	Turn struct {
		ID     string          `json:"id"`
		Status json.RawMessage `json:"status"`
	} `json:"turn"`
}

func projectThread(result json.RawMessage) (string, DisconnectReason) {
	if containsModelReroute(result) {
		return "", DisconnectModelRerouted
	}
	var response threadResponse
	if json.Unmarshal(result, &response) != nil || !identifierPattern.MatchString(response.Thread.ID) {
		return "", DisconnectUnsupportedLifecycle
	}
	return response.Thread.ID, ""
}

func projectTurn(result json.RawMessage) (string, string, bool, DisconnectReason) {
	if containsModelReroute(result) {
		return "", "", false, DisconnectModelRerouted
	}
	var response turnResponse
	if json.Unmarshal(result, &response) != nil || (response.Thread.ID != "" && !identifierPattern.MatchString(response.Thread.ID)) || !identifierPattern.MatchString(response.Turn.ID) {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	if !inProgressTurnStatus(response.Turn.Status) {
		return "", "", false, DisconnectUnsupportedLifecycle
	}
	return response.Thread.ID, response.Turn.ID, true, ""
}

func inProgressTurnStatus(raw json.RawMessage) bool {
	var value string
	if json.Unmarshal(raw, &value) == nil {
		return value == "inProgress"
	}
	fields, ok := objectFields(raw, "type")
	if !ok {
		return false
	}
	return json.Unmarshal(fields["type"], &value) == nil && value == "inProgress"
}

func containsModelReroute(raw json.RawMessage) bool {
	type rerouteMetadata struct {
		Rerouted bool `json:"modelRerouted"`
	}
	var metadata struct {
		rerouteMetadata
		Thread rerouteMetadata `json:"thread"`
		Turn   rerouteMetadata `json:"turn"`
	}
	return json.Unmarshal(raw, &metadata) == nil && (metadata.Rerouted || metadata.Thread.Rerouted || metadata.Turn.Rerouted)
}
