package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sort"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	humanReviewPolicyRef              = "human-review"
	nativeAutoReviewPolicyRef         = "native-auto-review"
	workspaceWritePolicyRef           = "workspace-write"
	broaderNativeSandboxPolicyRef     = "broader-native-sandbox"
	providerApprovalPolicyUntrusted   = "untrusted"
	providerApprovalsReviewerUser     = "user"
	providerApprovalsReviewerAuto     = "auto_review"
	providerSandboxWorkspaceWrite     = "workspace-write"
	providerSandboxTypeWorkspaceWrite = "workspaceWrite"
	providerSandboxDangerFullAccess   = "danger-full-access"
	providerSandboxTypeDangerFull     = "dangerFullAccess"
	requestAttestationCapabilityRef   = "request-attestation"
	providerCapabilityAttestation     = "requestAttestation"
	maxNativePolicyOptions            = 16
	maxCapabilityOptions              = 64
)

var (
	ErrModelPolicyUnavailable = errors.New("app server model policy is unavailable")
	ErrModelPolicyRejected    = errors.New("app server model policy was rejected")
)

// NativeApprovalPolicyOption is a fixture-backed, provider-private
// advertisement reduced to one opaque stable approval/reviewer reference.
// An exact provider mapping, when present, remains private to this package.
// AuthorityExpanding is descriptive policy evidence, never authorization.
type NativeApprovalPolicyOption struct {
	PolicyRef          string
	Stable             bool
	Available          bool
	AuthorityExpanding bool
	providerPolicy     string
	providerReviewer   string
}

// NativeSandboxPolicyOption is a fixture-backed, provider-private
// advertisement reduced to one opaque stable sandbox reference. An exact
// provider mapping, when present, remains private to this package. A projected
// sandbox may never carry thread shell-command or policy-bypass authority.
type NativeSandboxPolicyOption struct {
	PolicyRef                string
	Stable                   bool
	Available                bool
	AuthorityExpanding       bool
	ThreadShellCommand       bool
	BypassesPolicyValidation bool
	providerSandbox          string
	providerSandboxType      string
}

// NativePolicyAdvertisement keeps approval/reviewer and sandbox choices in
// separate dimensions. Opaque references are projection evidence only; the
// lifecycle resolver may use only a separately retained exact private mapping.
type NativePolicyAdvertisement struct {
	Approval []NativeApprovalPolicyOption
	Sandbox  []NativeSandboxPolicyOption
}

// NativePolicyCatalog is the bounded safe projection pinned to one supervisor.
// CatalogRef changes when either independently advertised dimension changes.
type NativePolicyCatalog struct {
	CatalogRef string
	Approval   []NativeApprovalPolicyOption
	Sandbox    []NativeSandboxPolicyOption
}

// NativePolicySelection names one exact option in each policy dimension.
// Confirmation is explicit and separate so one choice cannot confirm another.
type NativePolicySelection struct {
	CatalogRef               string
	ApprovalRef              string
	ApprovalSessionConfirmed bool
	SandboxRef               string
	SandboxSessionConfirmed  bool
}

// CapabilityOption is fixture-backed policy evidence for one opaque stable
// capability. Available and Supported are independent: availability never
// implies that Dockpipe policy supports or enables the capability. An exact
// private mapping, when present, is catalog evidence only and is not
// initialization or lifecycle dispatch.
type CapabilityOption struct {
	CapabilityRef      string
	Stable             bool
	Available          bool
	Supported          bool
	AuthorityExpanding bool
	Experimental       bool
	providerCapability string
	providerEnabled    bool
}

// CapabilityAdvertisement is a complete fixture-backed capability view. It is
// projection evidence only and is never dispatched to a lifecycle request.
type CapabilityAdvertisement struct {
	Capabilities []CapabilityOption
}

// CapabilityCatalog is the bounded safe projection pinned to one supervisor.
type CapabilityCatalog struct {
	CatalogRef   string
	Capabilities []CapabilityOption
}

// CapabilityChoice enables one exact advertised capability reference. Each
// choice carries only its own per-session confirmation evidence.
type CapabilityChoice struct {
	CapabilityRef    string
	SessionConfirmed bool
}

// CapabilitySelection names the exact pinned catalog and the individually
// enabled subset. An empty Enabled list is the baseline.
type CapabilitySelection struct {
	CatalogRef string
	Enabled    []CapabilityChoice
}

// Catalog projects the initialized child's currently advertised stable model
// and reasoning combinations. The safe projection is pinned to this supervisor
// so a later selection cannot be checked against a substituted catalog.
func (s *Supervisor) Catalog(ctx context.Context) (providersession.ModelReasoningCatalog, error) {
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if !s.lifecycleMu.LockContext(ctx) {
		return providersession.ModelReasoningCatalog{}, errors.Join(ErrModelPolicyUnavailable, ctx.Err())
	}
	defer s.lifecycleMu.Unlock()

	return s.loadModelCatalog(ctx)
}

func (s *Supervisor) loadModelCatalog(ctx context.Context) (providersession.ModelReasoningCatalog, error) {
	s.mu.RLock()
	client := s.client
	if !s.ownsLifecycleClientLocked(client) {
		s.mu.RUnlock()
		return providersession.ModelReasoningCatalog{}, s.rejectModelPolicy(DisconnectLifecycleRejected)
	}
	if s.modelCatalog != nil {
		catalog := cloneModelReasoningCatalog(*s.modelCatalog)
		s.mu.RUnlock()
		return catalog, nil
	}
	ready := s.state == providersession.StateReady && s.lifecycle.threadID == "" && !s.lifecycle.startPending
	s.mu.RUnlock()
	if !ready {
		return providersession.ModelReasoningCatalog{}, s.rejectModelPolicy(DisconnectLifecycleRejected)
	}

	result, err := s.lifecycleRequest(ctx, client, "model/list", map[string]any{})
	if err != nil {
		if errors.Is(err, ErrClaimRejected) {
			return providersession.ModelReasoningCatalog{}, errors.Join(ErrModelPolicyUnavailable, err)
		}
		s.fail(client.failureReason())
		return providersession.ModelReasoningCatalog{}, ErrModelPolicyUnavailable
	}
	catalog, reason := projectModelReasoningCatalog(result)
	if reason != "" {
		return providersession.ModelReasoningCatalog{}, s.rejectModelPolicy(reason)
	}
	defaultModel, imageModels := advertisedModelMetadata(result)

	s.mu.Lock()
	if !s.policySelectionReadyLocked(client) {
		s.mu.Unlock()
		return providersession.ModelReasoningCatalog{}, s.rejectModelPolicy(DisconnectLifecycleRejected)
	}
	stored := cloneModelReasoningCatalog(catalog)
	s.modelCatalog = &stored
	s.defaultModel = defaultModel
	s.imageModels = imageModels
	s.mu.Unlock()
	return cloneModelReasoningCatalog(catalog), nil
}

// policySelectionReadyLocked verifies that the same live child may still
// establish policy. The caller must hold s.mu.
func (s *Supervisor) policySelectionReadyLocked(client *protocolClient) bool {
	return s.ownsLifecycleClientLocked(client) && s.state == providersession.StateReady &&
		s.lifecycle.threadID == "" && !s.lifecycle.startPending
}

// SelectModelReasoning validates and pins one exact combination from Catalog.
// The returned snapshot keeps the existing human-review/workspace-write policy;
// native policy and capability selection require separate seams.
func (s *Supervisor) SelectModelReasoning(selection providersession.ModelReasoningSelection) (providersession.EffectivePolicySnapshot, error) {
	return s.selectModelReasoning(context.Background(), selection)
}

func (s *Supervisor) selectModelReasoning(ctx context.Context, selection providersession.ModelReasoningSelection) (providersession.EffectivePolicySnapshot, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return providersession.EffectivePolicySnapshot{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	s.mu.RLock()
	client := s.client
	ready := s.policySelectionReadyLocked(client)
	if !ready || s.modelCatalog == nil {
		s.mu.RUnlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	catalog := cloneModelReasoningCatalog(*s.modelCatalog)
	if s.effectivePolicy != nil {
		policy := cloneEffectivePolicy(*s.effectivePolicy)
		s.mu.RUnlock()
		if policy.Selection != selection {
			return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		if err := ctx.Err(); err != nil {
			return providersession.EffectivePolicySnapshot{}, err
		}
		return policy, nil
	}
	s.mu.RUnlock()

	if err := selection.Validate(catalog); err != nil {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	policy := baselineEffectivePolicy(selection)
	if err := policy.Validate(catalog); err != nil {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}

	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, err
	}
	if !s.policySelectionReadyLocked(client) {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	stored := cloneEffectivePolicy(policy)
	s.effectivePolicy = &stored
	s.mu.Unlock()
	return cloneEffectivePolicy(policy), nil
}

func baselineEffectivePolicy(selection providersession.ModelReasoningSelection) providersession.EffectivePolicySnapshot {
	return providersession.EffectivePolicySnapshot{
		Selection:             selection,
		EffectiveModelRef:     selection.ModelRef,
		EffectiveReasoningRef: selection.ReasoningRef,
		Approval: providersession.PolicySelection{
			SelectedRef:  humanReviewPolicyRef,
			EffectiveRef: humanReviewPolicyRef,
		},
		Sandbox: providersession.PolicySelection{
			SelectedRef:  workspaceWritePolicyRef,
			EffectiveRef: workspaceWritePolicyRef,
		},
	}
}

// ProjectNativePolicies validates and pins one complete fixture-backed stable
// policy advertisement against the existing model snapshot. It performs no
// provider request and grants no lifecycle authority.
func (s *Supervisor) ProjectNativePolicies(advertisement NativePolicyAdvertisement) (NativePolicyCatalog, error) {
	return s.projectNativePolicies(context.Background(), advertisement)
}

func (s *Supervisor) projectNativePolicies(ctx context.Context, advertisement NativePolicyAdvertisement) (NativePolicyCatalog, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return NativePolicyCatalog{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	catalog, reason := projectNativePolicyCatalog(advertisement)
	if reason != "" {
		return NativePolicyCatalog{}, s.rejectModelPolicyContext(ctx, reason)
	}

	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return NativePolicyCatalog{}, err
	}
	ready := s.policySelectionReadyLocked(s.client) && s.modelCatalog != nil && s.effectivePolicy != nil
	if !ready {
		s.mu.Unlock()
		return NativePolicyCatalog{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	if s.nativePolicyCatalog != nil {
		pinned := cloneNativePolicyCatalog(*s.nativePolicyCatalog)
		s.mu.Unlock()
		if !sameNativePolicyCatalog(pinned, catalog) {
			return NativePolicyCatalog{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		if err := ctx.Err(); err != nil {
			return NativePolicyCatalog{}, err
		}
		return pinned, nil
	}
	stored := cloneNativePolicyCatalog(catalog)
	s.nativePolicyCatalog = &stored
	s.mu.Unlock()
	return cloneNativePolicyCatalog(catalog), nil
}

// SelectNativePolicies independently validates one exact approval/reviewer and
// one exact sandbox reference. Authority-expanding choices require their own
// per-session confirmations. Lifecycle use still requires every other pinned
// dimension plus an exact provider-private mapping.
func (s *Supervisor) SelectNativePolicies(selection NativePolicySelection) (providersession.EffectivePolicySnapshot, error) {
	return s.selectNativePolicies(context.Background(), selection)
}

func (s *Supervisor) selectNativePolicies(ctx context.Context, selection NativePolicySelection) (providersession.EffectivePolicySnapshot, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return providersession.EffectivePolicySnapshot{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	s.mu.RLock()
	client := s.client
	ready := s.policySelectionReadyLocked(client) && s.modelCatalog != nil && s.nativePolicyCatalog != nil && s.effectivePolicy != nil
	if !ready {
		s.mu.RUnlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	modelCatalog := cloneModelReasoningCatalog(*s.modelCatalog)
	policyCatalog := cloneNativePolicyCatalog(*s.nativePolicyCatalog)
	policy := cloneEffectivePolicy(*s.effectivePolicy)
	alreadySelected := s.nativePoliciesSelected
	s.mu.RUnlock()

	if selection.CatalogRef != policyCatalog.CatalogRef {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	approval, approvalOK := advertisedApprovalPolicy(policyCatalog, selection.ApprovalRef)
	sandbox, sandboxOK := advertisedSandboxPolicy(policyCatalog, selection.SandboxRef)
	if !approvalOK || !sandboxOK || approval.AuthorityExpanding != selection.ApprovalSessionConfirmed || sandbox.AuthorityExpanding != selection.SandboxSessionConfirmed {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}

	selectedApproval := providersession.PolicySelection{SelectedRef: approval.PolicyRef, EffectiveRef: approval.PolicyRef, AuthorityExpanding: approval.AuthorityExpanding, SessionConfirmed: selection.ApprovalSessionConfirmed}
	selectedSandbox := providersession.PolicySelection{SelectedRef: sandbox.PolicyRef, EffectiveRef: sandbox.PolicyRef, AuthorityExpanding: sandbox.AuthorityExpanding, SessionConfirmed: selection.SandboxSessionConfirmed}
	if alreadySelected && (policy.Approval != selectedApproval || policy.Sandbox != selectedSandbox) {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	policy.Approval, policy.Sandbox = selectedApproval, selectedSandbox
	if err := policy.Validate(modelCatalog); err != nil {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}

	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, err
	}
	if !s.policySelectionReadyLocked(client) {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	stored := cloneEffectivePolicy(policy)
	s.effectivePolicy = &stored
	s.nativePoliciesSelected = true
	s.mu.Unlock()
	return cloneEffectivePolicy(policy), nil
}

// ProjectCapabilities validates and pins one complete fixture-backed stable
// capability advertisement. It does not infer support from availability or
// enable any capability.
func (s *Supervisor) ProjectCapabilities(advertisement CapabilityAdvertisement) (CapabilityCatalog, error) {
	return s.projectCapabilities(context.Background(), advertisement)
}

func (s *Supervisor) projectCapabilities(ctx context.Context, advertisement CapabilityAdvertisement) (CapabilityCatalog, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return CapabilityCatalog{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	catalog, reason := projectCapabilityCatalog(advertisement)
	if reason != "" {
		return CapabilityCatalog{}, s.rejectModelPolicyContext(ctx, reason)
	}

	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return CapabilityCatalog{}, err
	}
	ready := s.policySelectionReadyLocked(s.client) && s.modelCatalog != nil && s.nativePolicyCatalog != nil && s.effectivePolicy != nil && s.nativePoliciesSelected
	if !ready {
		s.mu.Unlock()
		return CapabilityCatalog{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	if s.capabilityCatalog != nil {
		pinned := cloneCapabilityCatalog(*s.capabilityCatalog)
		s.mu.Unlock()
		if !sameCapabilityCatalog(pinned, catalog) {
			return CapabilityCatalog{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		if err := ctx.Err(); err != nil {
			return CapabilityCatalog{}, err
		}
		return pinned, nil
	}
	stored := cloneCapabilityCatalog(catalog)
	s.capabilityCatalog = &stored
	s.mu.Unlock()
	return cloneCapabilityCatalog(catalog), nil
}

// SelectCapabilities validates one exact enabled subset. Zero enabled
// capabilities is the baseline. Every enabled authority-expanding or
// experimental capability requires its own per-session confirmation. The
// resulting effective-policy snapshot may authorize only the zero-enabled
// lifecycle baseline. Retaining a private mapping does not wire it into
// initialization or lifecycle dispatch.
func (s *Supervisor) SelectCapabilities(selection CapabilitySelection) (providersession.EffectivePolicySnapshot, error) {
	return s.selectCapabilities(context.Background(), selection)
}

func (s *Supervisor) selectCapabilities(ctx context.Context, selection CapabilitySelection) (providersession.EffectivePolicySnapshot, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return providersession.EffectivePolicySnapshot{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	s.mu.RLock()
	client := s.client
	ready := s.policySelectionReadyLocked(client) && s.modelCatalog != nil && s.capabilityCatalog != nil && s.effectivePolicy != nil && s.nativePoliciesSelected
	if !ready {
		s.mu.RUnlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	modelCatalog := cloneModelReasoningCatalog(*s.modelCatalog)
	capabilityCatalog := cloneCapabilityCatalog(*s.capabilityCatalog)
	policy := cloneEffectivePolicy(*s.effectivePolicy)
	alreadySelected := s.capabilitiesSelected
	s.mu.RUnlock()

	if selection.CatalogRef != capabilityCatalog.CatalogRef || len(selection.Enabled) > len(capabilityCatalog.Capabilities) {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	enabled := make(map[string]CapabilityChoice, len(selection.Enabled))
	for _, choice := range selection.Enabled {
		if !validID(choice.CapabilityRef) {
			return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		if _, duplicate := enabled[choice.CapabilityRef]; duplicate {
			return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		option, advertised := advertisedCapability(capabilityCatalog, choice.CapabilityRef)
		requiresConfirmation := option.AuthorityExpanding || option.Experimental
		if !advertised || !option.Supported || choice.SessionConfirmed != requiresConfirmation {
			return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
		}
		enabled[choice.CapabilityRef] = choice
	}

	records := make([]providersession.CapabilityRecord, 0, len(capabilityCatalog.Capabilities))
	for _, option := range capabilityCatalog.Capabilities {
		choice, isEnabled := enabled[option.CapabilityRef]
		records = append(records, providersession.CapabilityRecord{
			CapabilityRef:      option.CapabilityRef,
			Supported:          option.Supported,
			UserEnabled:        isEnabled,
			AuthorityExpanding: option.AuthorityExpanding,
			Experimental:       option.Experimental,
			SessionConfirmed:   isEnabled && choice.SessionConfirmed,
		})
	}
	if alreadySelected && !sameCapabilityRecords(policy.Capabilities, records) {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	policy.Capabilities = records
	if err := policy.Validate(modelCatalog); err != nil {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}

	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, err
	}
	if !s.policySelectionReadyLocked(client) {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	stored := cloneEffectivePolicy(policy)
	s.effectivePolicy = &stored
	s.capabilitiesSelected = true
	s.mu.Unlock()
	return cloneEffectivePolicy(policy), nil
}

// BaselineLifecyclePolicy constructs the exact non-expanding first-consumer
// policy. Provider-private values remain owned by this package.
func BaselineLifecyclePolicy(workspace, model, reasoning string) (LifecyclePolicy, error) {
	policy := LifecyclePolicy{
		Workspace:       workspace,
		WritableRoots:   []string{workspace},
		Sandbox:         providerSandboxWorkspaceWrite,
		ApprovalPolicy:  providerApprovalPolicyUntrusted,
		Reviewer:        providerApprovalsReviewerUser,
		Model:           model,
		ReasoningEffort: reasoning,
		ModelProvider:   "openai",
	}
	if err := policy.validate(); err != nil {
		return LifecyclePolicy{}, err
	}
	return policy, nil
}

// SelectBaselinePolicy validates the exact requested model/reasoning pair
// against the live catalog, then pins the proven human-review/workspace-write
// policy with every capability disabled. Availability never enables the
// retained request-attestation mapping.
func (s *Supervisor) SelectBaselinePolicy(ctx context.Context, model, reasoning string) (providersession.EffectivePolicySnapshot, error) {
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	return s.selectAgentPolicy(ctx, model, reasoning, "")
}

// SelectAgentPolicy selects the exact model and matching native sandbox mode.
func (s *Supervisor) SelectAgentPolicy(ctx context.Context, policy LifecyclePolicy) (providersession.EffectivePolicySnapshot, error) {
	ctx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return providersession.EffectivePolicySnapshot{}, err
	}
	if err := policy.validate(); err != nil {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	verifiedWorkspace := ""
	if policy.Sandbox == providerSandboxReadOnly {
		verifiedWorkspace = policy.Workspace
	} else if policy.Sandbox != providerSandboxWorkspaceWrite || policy.ApprovalPolicy != providerApprovalPolicyUntrusted ||
		policy.Reviewer != providerApprovalsReviewerUser || policy.AutoReview {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectPolicyMismatch)
	}
	return s.selectAgentPolicy(ctx, policy.Model, policy.ReasoningEffort, verifiedWorkspace)
}

type agentPolicyPins struct {
	catalogRef        string
	readOnlyWorkspace string
	native            NativePolicyCatalog
	capabilities      CapabilityCatalog
	effective         providersession.EffectivePolicySnapshot
}

func (s *Supervisor) selectAgentPolicy(ctx context.Context, model, reasoning, readOnlyWorkspace string) (providersession.EffectivePolicySnapshot, error) {
	if !s.lifecycleMu.LockContext(ctx) {
		return providersession.EffectivePolicySnapshot{}, ctx.Err()
	}
	defer s.lifecycleMu.Unlock()

	client, ready := s.lifecycleReady()
	if !ready {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, DisconnectLifecycleRejected)
	}
	if readOnlyWorkspace != "" {
		if err := ctx.Err(); err != nil {
			return providersession.EffectivePolicySnapshot{}, err
		}
		if err := s.verifyReadOnlyConfig(ctx, readOnlyWorkspace); err != nil {
			if !errors.Is(err, ErrClaimRejected) {
				s.fail(DisconnectUnsafeConfiguration)
			}
			return providersession.EffectivePolicySnapshot{}, err
		}
	}
	catalog, err := s.loadModelCatalog(ctx)
	if err != nil {
		return providersession.EffectivePolicySnapshot{}, err
	}
	pins, reason := prepareAgentPolicy(catalog, model, reasoning, readOnlyWorkspace)
	if reason != "" {
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, reason)
	}
	return s.commitAgentPolicy(ctx, client, pins)
}

func prepareAgentPolicy(catalog providersession.ModelReasoningCatalog,
	model string,
	reasoning string,
	readOnlyWorkspace string,
) (agentPolicyPins, DisconnectReason) {
	selection := providersession.ModelReasoningSelection{CatalogRef: catalog.CatalogRef, ModelRef: model, ReasoningRef: reasoning}
	if selection.Validate(catalog) != nil {
		return agentPolicyPins{}, DisconnectPolicyMismatch
	}
	policy := baselineEffectivePolicy(selection)
	advertisement := baselineNativePolicyAdvertisement()
	if readOnlyWorkspace != "" {
		policy.Approval = providersession.PolicySelection{SelectedRef: approvalNeverPolicyRef, EffectiveRef: approvalNeverPolicyRef}
		policy.Sandbox = providersession.PolicySelection{SelectedRef: readOnlyPolicyRef, EffectiveRef: readOnlyPolicyRef}
		advertisement.Approval = append(advertisement.Approval, NativeApprovalPolicyOption{
			PolicyRef: approvalNeverPolicyRef, Stable: true, Available: true,
			providerPolicy: providerApprovalPolicyNever, providerReviewer: providerApprovalsReviewerUser,
		})
		advertisement.Sandbox = append(advertisement.Sandbox, NativeSandboxPolicyOption{
			PolicyRef: readOnlyPolicyRef, Stable: true, Available: true,
			providerSandbox: providerSandboxReadOnly, providerSandboxType: "readOnly",
		})
	}
	native, reason := projectNativePolicyCatalog(advertisement)
	if reason != "" {
		return agentPolicyPins{}, reason
	}
	capabilities, reason := projectCapabilityCatalog(baselineCapabilityAdvertisement())
	if reason != "" {
		return agentPolicyPins{}, reason
	}
	for _, option := range capabilities.Capabilities {
		policy.Capabilities = append(policy.Capabilities, providersession.CapabilityRecord{
			CapabilityRef:      option.CapabilityRef,
			Supported:          option.Supported,
			AuthorityExpanding: option.AuthorityExpanding,
			Experimental:       option.Experimental,
		})
	}
	if policy.Validate(catalog) != nil {
		return agentPolicyPins{}, DisconnectPolicyMismatch
	}
	return agentPolicyPins{
		catalogRef: catalog.CatalogRef, readOnlyWorkspace: readOnlyWorkspace,
		native: native, capabilities: capabilities, effective: policy,
	}, ""
}

func (s *Supervisor) checkAgentPolicyPinsLocked(client *protocolClient, pins agentPolicyPins) DisconnectReason {
	if !s.policySelectionReadyLocked(client) || s.modelCatalog == nil {
		return DisconnectLifecycleRejected
	}
	if s.modelCatalog.CatalogRef != pins.catalogRef {
		return DisconnectPolicyMismatch
	}
	if bound := s.lifecycle.readOnlyWorkspace; bound != "" && bound != pins.readOnlyWorkspace {
		return DisconnectPolicyMismatch
	}
	if s.nativePolicyCatalog != nil && !sameNativePolicyCatalog(*s.nativePolicyCatalog, pins.native) {
		return DisconnectPolicyMismatch
	}
	if s.capabilityCatalog != nil && !sameCapabilityCatalog(*s.capabilityCatalog, pins.capabilities) {
		return DisconnectPolicyMismatch
	}
	if prior := s.effectivePolicy; prior != nil {
		if prior.Selection != pins.effective.Selection ||
			prior.EffectiveModelRef != pins.effective.EffectiveModelRef ||
			prior.EffectiveReasoningRef != pins.effective.EffectiveReasoningRef {
			return DisconnectPolicyMismatch
		}
		if s.nativePoliciesSelected && (prior.Approval != pins.effective.Approval || prior.Sandbox != pins.effective.Sandbox) {
			return DisconnectPolicyMismatch
		}
		if s.capabilitiesSelected && !sameCapabilityRecords(prior.Capabilities, pins.effective.Capabilities) {
			return DisconnectPolicyMismatch
		}
	}
	return ""
}

func (s *Supervisor) commitAgentPolicy(ctx context.Context, client *protocolClient, pins agentPolicyPins) (providersession.EffectivePolicySnapshot, error) {
	s.mu.Lock()
	if err := ctx.Err(); err != nil {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, err
	}
	if reason := s.checkAgentPolicyPinsLocked(client, pins); reason != "" {
		s.mu.Unlock()
		return providersession.EffectivePolicySnapshot{}, s.rejectModelPolicyContext(ctx, reason)
	}

	s.lifecycle.readOnlyWorkspace = pins.readOnlyWorkspace
	s.nativePolicyCatalog = &pins.native
	s.capabilityCatalog = &pins.capabilities
	s.effectivePolicy = &pins.effective
	s.nativePoliciesSelected = true
	s.capabilitiesSelected = true
	s.mu.Unlock()
	return cloneEffectivePolicy(pins.effective), nil
}

func baselineNativePolicyAdvertisement() NativePolicyAdvertisement {
	return NativePolicyAdvertisement{
		Approval: []NativeApprovalPolicyOption{
			{PolicyRef: humanReviewPolicyRef, Stable: true, Available: true, providerPolicy: providerApprovalPolicyUntrusted, providerReviewer: providerApprovalsReviewerUser},
			{PolicyRef: nativeAutoReviewPolicyRef, Stable: true, Available: true, AuthorityExpanding: true, providerPolicy: providerApprovalPolicyUntrusted, providerReviewer: providerApprovalsReviewerAuto},
		},
		Sandbox: []NativeSandboxPolicyOption{
			{PolicyRef: workspaceWritePolicyRef, Stable: true, Available: true, providerSandbox: providerSandboxWorkspaceWrite, providerSandboxType: providerSandboxTypeWorkspaceWrite},
			{PolicyRef: broaderNativeSandboxPolicyRef, Stable: true, Available: true, AuthorityExpanding: true, providerSandbox: providerSandboxDangerFullAccess, providerSandboxType: providerSandboxTypeDangerFull},
		},
	}
}

func baselineCapabilityAdvertisement() CapabilityAdvertisement {
	return CapabilityAdvertisement{Capabilities: []CapabilityOption{{
		CapabilityRef:      requestAttestationCapabilityRef,
		Stable:             true,
		Available:          true,
		Supported:          true,
		AuthorityExpanding: true,
		providerCapability: providerCapabilityAttestation,
		providerEnabled:    true,
	}}}
}

func (s *Supervisor) rejectModelPolicyContext(ctx context.Context, reason DisconnectReason) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	return s.rejectModelPolicy(reason)
}

func (s *Supervisor) rejectModelPolicy(reason DisconnectReason) error {
	s.fail(reason)
	return ErrModelPolicyRejected
}

type modelCatalogResponse struct {
	Data       []json.RawMessage `json:"data"`
	NextCursor json.RawMessage   `json:"nextCursor"`
}

type modelCatalogEntry struct {
	ID                        string            `json:"id"`
	IsDefault                 bool              `json:"isDefault"`
	SupportedReasoningEfforts []json.RawMessage `json:"supportedReasoningEfforts"`
	InputModalities           json.RawMessage   `json:"inputModalities"`
}

// PreferredModelReasoning selects a provider-advertised default for a fresh
// turn. An explicit model is accepted only if its exact ID is advertised.
func (s *Supervisor) PreferredModelReasoning(ctx context.Context, requested, effort string) (string, string, error) {
	catalog, err := s.Catalog(ctx)
	if err != nil {
		return "", "", err
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	if !s.ownsLifecycleClientLocked(s.client) {
		return "", "", ErrModelPolicyUnavailable
	}
	model := requested
	if model == "" {
		model = s.defaultModel
		if model == "" {
			model = catalog.Options[0].ModelRef
			for _, option := range catalog.Options {
				if option.ModelRef == PinnedModel {
					model = PinnedModel
					break
				}
			}
		}
	}

	if effort == "" {
		effort = PinnedReasoningEffort
	}
	selection := providersession.ModelReasoningSelection{CatalogRef: catalog.CatalogRef, ModelRef: model, ReasoningRef: effort}
	if selection.Validate(catalog) != nil {
		return "", "", ErrModelPolicyRejected
	}
	return model, effort, nil
}

// supportsImageModelLocked reads the pinned model catalog. The caller must hold s.mu.
func (s *Supervisor) supportsImageModelLocked(model string) bool {
	return s.initialization.StableWire && s.imageModels[model]
}

// advertisedModelMetadata is called only after the reasoning catalog validates.
// Missing modalities or ambiguous model IDs have no image capability.
func advertisedModelMetadata(result json.RawMessage) (string, map[string]bool) {
	var response modelCatalogResponse
	if json.Unmarshal(result, &response) != nil {
		return "", nil
	}
	var defaultModel string
	models := make(map[string]bool, len(response.Data))
	for _, raw := range response.Data {
		var model modelCatalogEntry
		if json.Unmarshal(raw, &model) != nil {
			continue
		}
		if model.IsDefault && (defaultModel == "" || model.ID < defaultModel) {
			defaultModel = model.ID
		}
		if _, duplicate := models[model.ID]; duplicate {
			models[model.ID] = false
			continue
		}
		models[model.ID] = model.acceptsImages()
	}
	return defaultModel, models
}

func (model modelCatalogEntry) acceptsImages() bool {
	var modalities []string
	return json.Unmarshal(model.InputModalities, &modalities) == nil &&
		len(modalities) == 2 && slices.Contains(modalities, "text") && slices.Contains(modalities, "image")
}

type modelCatalogEffort struct {
	ReasoningEffort string `json:"reasoningEffort"`
}

func projectModelReasoningCatalog(result json.RawMessage) (providersession.ModelReasoningCatalog, DisconnectReason) {
	if containsModelReroute(result) {
		return providersession.ModelReasoningCatalog{}, DisconnectModelRerouted
	}
	fields, ok := objectFields(result, "data", "nextCursor")
	if !ok || len(fields["data"]) == 0 {
		return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
	}
	var response modelCatalogResponse
	if json.Unmarshal(result, &response) != nil || len(response.Data) == 0 || catalogHasNextPage(response.NextCursor) {
		return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
	}

	options := make([]providersession.ModelReasoningOption, 0, len(response.Data))
	for _, rawModel := range response.Data {
		if !uniqueJSONObjectKeys(rawModel) {
			return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
		}
		var model modelCatalogEntry
		if json.Unmarshal(rawModel, &model) != nil || len(model.SupportedReasoningEfforts) == 0 {
			return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
		}
		for _, rawEffort := range model.SupportedReasoningEfforts {
			if !uniqueJSONObjectKeys(rawEffort) {
				return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
			}
			var effort modelCatalogEffort
			if json.Unmarshal(rawEffort, &effort) != nil {
				return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
			}
			options = append(options, providersession.ModelReasoningOption{ModelRef: model.ID, ReasoningRef: effort.ReasoningEffort})
		}
	}
	sort.Slice(options, func(i, j int) bool {
		if options[i].ModelRef == options[j].ModelRef {
			return options[i].ReasoningRef < options[j].ReasoningRef
		}
		return options[i].ModelRef < options[j].ModelRef
	})
	catalog := providersession.ModelReasoningCatalog{CatalogRef: modelCatalogReference(options), Options: options}
	if err := catalog.Validate(); err != nil {
		return providersession.ModelReasoningCatalog{}, DisconnectUnsupportedCapability
	}
	return catalog, ""
}

func catalogHasNextPage(raw json.RawMessage) bool {
	if len(raw) == 0 || string(raw) == "null" {
		return false
	}
	var cursor string
	return json.Unmarshal(raw, &cursor) != nil || cursor != ""
}

func modelCatalogReference(options []providersession.ModelReasoningOption) string {
	hash := sha256.New()
	for _, option := range options {
		_, _ = hash.Write([]byte(option.ModelRef))
		_, _ = hash.Write([]byte{0})
		_, _ = hash.Write([]byte(option.ReasoningRef))
		_, _ = hash.Write([]byte{0})
	}
	return fmt.Sprintf("catalog-%x", hash.Sum(nil))
}

func projectNativePolicyCatalog(advertisement NativePolicyAdvertisement) (NativePolicyCatalog, DisconnectReason) {
	if len(advertisement.Approval) == 0 || len(advertisement.Approval) > maxNativePolicyOptions || len(advertisement.Sandbox) == 0 || len(advertisement.Sandbox) > maxNativePolicyOptions {
		return NativePolicyCatalog{}, DisconnectUnsupportedCapability
	}
	approval := append([]NativeApprovalPolicyOption(nil), advertisement.Approval...)
	sandbox := append([]NativeSandboxPolicyOption(nil), advertisement.Sandbox...)
	sort.Slice(approval, func(i, j int) bool { return approval[i].PolicyRef < approval[j].PolicyRef })
	sort.Slice(sandbox, func(i, j int) bool { return sandbox[i].PolicyRef < sandbox[j].PolicyRef })

	baselineApproval, mappedNonBaselineApproval, baselineSandbox, mappedNonBaselineSandbox := false, false, false, false
	seen := make(map[string]struct{}, len(approval)+len(sandbox))
	for _, option := range approval {
		if !validID(option.PolicyRef) || !option.Stable || !option.Available || !validOptionalApprovalMapping(option) {
			return NativePolicyCatalog{}, DisconnectUnsupportedCapability
		}
		key := "approval\x00" + option.PolicyRef
		if _, exists := seen[key]; exists {
			return NativePolicyCatalog{}, DisconnectUnsupportedCapability
		}
		seen[key] = struct{}{}
		if option.providerPolicy != "" {
			mappingKey := "approval-mapping\x00" + option.providerPolicy + "\x00" + option.providerReviewer
			if _, exists := seen[mappingKey]; exists {
				return NativePolicyCatalog{}, DisconnectUnsupportedCapability
			}
			seen[mappingKey] = struct{}{}
		}
		if option.PolicyRef == humanReviewPolicyRef {
			if option.AuthorityExpanding {
				return NativePolicyCatalog{}, DisconnectPolicyMismatch
			}
			baselineApproval = true
		}
		if option.PolicyRef == nativeAutoReviewPolicyRef {
			if !option.AuthorityExpanding {
				return NativePolicyCatalog{}, DisconnectPolicyMismatch
			}
			mappedNonBaselineApproval = true
		}
	}
	for _, option := range sandbox {
		if !validID(option.PolicyRef) || !option.Stable || !option.Available || option.ThreadShellCommand || option.BypassesPolicyValidation || !validOptionalSandboxMapping(option) {
			return NativePolicyCatalog{}, DisconnectUnsupportedCapability
		}
		key := "sandbox\x00" + option.PolicyRef
		if _, exists := seen[key]; exists {
			return NativePolicyCatalog{}, DisconnectUnsupportedCapability
		}
		seen[key] = struct{}{}
		if option.providerSandbox != "" {
			mappingKey := "sandbox-mapping\x00" + option.providerSandbox + "\x00" + option.providerSandboxType
			if _, exists := seen[mappingKey]; exists {
				return NativePolicyCatalog{}, DisconnectUnsupportedCapability
			}
			seen[mappingKey] = struct{}{}
		}
		if option.PolicyRef == workspaceWritePolicyRef {
			if option.AuthorityExpanding {
				return NativePolicyCatalog{}, DisconnectPolicyMismatch
			}
			baselineSandbox = true
		}
		if option.PolicyRef == broaderNativeSandboxPolicyRef {
			if !option.AuthorityExpanding {
				return NativePolicyCatalog{}, DisconnectPolicyMismatch
			}
			mappedNonBaselineSandbox = true
		}
	}
	if !baselineApproval || !mappedNonBaselineApproval || !baselineSandbox || !mappedNonBaselineSandbox {
		return NativePolicyCatalog{}, DisconnectPolicyMismatch
	}
	catalog := NativePolicyCatalog{Approval: approval, Sandbox: sandbox}
	catalog.CatalogRef = nativePolicyCatalogReference(catalog)
	return catalog, ""
}

func nativePolicyCatalogReference(catalog NativePolicyCatalog) string {
	hash := sha256.New()
	for _, option := range catalog.Approval {
		_, _ = fmt.Fprintf(hash, "approval\x00%s\x00%t\x00%s\x00%s\x00", option.PolicyRef, option.AuthorityExpanding, option.providerPolicy, option.providerReviewer)
	}
	for _, option := range catalog.Sandbox {
		_, _ = fmt.Fprintf(hash, "sandbox\x00%s\x00%t\x00%s\x00%s\x00", option.PolicyRef, option.AuthorityExpanding, option.providerSandbox, option.providerSandboxType)
	}
	return fmt.Sprintf("policy-catalog-%x", hash.Sum(nil))
}

func validOptionalApprovalMapping(option NativeApprovalPolicyOption) bool {
	switch option.PolicyRef {
	case approvalNeverPolicyRef:
		return !option.AuthorityExpanding && option.providerPolicy == providerApprovalPolicyNever && option.providerReviewer == providerApprovalsReviewerUser
	case humanReviewPolicyRef:
		return option.providerPolicy == providerApprovalPolicyUntrusted && option.providerReviewer == providerApprovalsReviewerUser
	case nativeAutoReviewPolicyRef:
		return option.providerPolicy == providerApprovalPolicyUntrusted && option.providerReviewer == providerApprovalsReviewerAuto
	default:
		return option.providerPolicy == "" && option.providerReviewer == ""
	}
}

func validOptionalSandboxMapping(option NativeSandboxPolicyOption) bool {
	switch option.PolicyRef {
	case readOnlyPolicyRef:
		return !option.AuthorityExpanding && option.providerSandbox == providerSandboxReadOnly && option.providerSandboxType == "readOnly"
	case workspaceWritePolicyRef:
		return option.providerSandbox == providerSandboxWorkspaceWrite && option.providerSandboxType == providerSandboxTypeWorkspaceWrite
	case broaderNativeSandboxPolicyRef:
		return option.providerSandbox == providerSandboxDangerFullAccess && option.providerSandboxType == providerSandboxTypeDangerFull
	default:
		return option.providerSandbox == "" && option.providerSandboxType == ""
	}
}

func projectCapabilityCatalog(advertisement CapabilityAdvertisement) (CapabilityCatalog, DisconnectReason) {
	if len(advertisement.Capabilities) == 0 || len(advertisement.Capabilities) > maxCapabilityOptions {
		return CapabilityCatalog{}, DisconnectUnsupportedCapability
	}
	capabilities := append([]CapabilityOption(nil), advertisement.Capabilities...)
	sort.Slice(capabilities, func(i, j int) bool { return capabilities[i].CapabilityRef < capabilities[j].CapabilityRef })
	seen := make(map[string]struct{}, len(capabilities))
	mappedCapability := false
	for _, option := range capabilities {
		if !validID(option.CapabilityRef) || !option.Stable || !option.Available || !validOptionalCapabilityMapping(option) {
			return CapabilityCatalog{}, DisconnectUnsupportedCapability
		}
		if _, duplicate := seen[option.CapabilityRef]; duplicate {
			return CapabilityCatalog{}, DisconnectUnsupportedCapability
		}
		seen[option.CapabilityRef] = struct{}{}
		if option.providerCapability != "" {
			mappingKey := "capability-mapping\x00" + option.providerCapability
			if _, duplicate := seen[mappingKey]; duplicate {
				return CapabilityCatalog{}, DisconnectUnsupportedCapability
			}
			seen[mappingKey] = struct{}{}
		}
		if option.CapabilityRef == requestAttestationCapabilityRef {
			if !option.Supported || !option.AuthorityExpanding || option.Experimental {
				return CapabilityCatalog{}, DisconnectPolicyMismatch
			}
			mappedCapability = true
		}
	}
	if !mappedCapability {
		return CapabilityCatalog{}, DisconnectPolicyMismatch
	}
	catalog := CapabilityCatalog{Capabilities: capabilities}
	catalog.CatalogRef = capabilityCatalogReference(catalog)
	return catalog, ""
}

func capabilityCatalogReference(catalog CapabilityCatalog) string {
	hash := sha256.New()
	for _, option := range catalog.Capabilities {
		_, _ = fmt.Fprintf(hash, "capability\x00%s\x00%t\x00%t\x00%t\x00%s\x00%t\x00", option.CapabilityRef, option.Supported, option.AuthorityExpanding, option.Experimental, option.providerCapability, option.providerEnabled)
	}
	return fmt.Sprintf("capability-catalog-%x", hash.Sum(nil))
}

func validOptionalCapabilityMapping(option CapabilityOption) bool {
	switch option.CapabilityRef {
	case requestAttestationCapabilityRef:
		return option.providerCapability == providerCapabilityAttestation && option.providerEnabled
	default:
		return option.providerCapability == "" && !option.providerEnabled
	}
}

func advertisedCapability(catalog CapabilityCatalog, ref string) (CapabilityOption, bool) {
	for _, option := range catalog.Capabilities {
		if option.CapabilityRef == ref {
			return option, true
		}
	}
	return CapabilityOption{}, false
}

func advertisedApprovalPolicy(catalog NativePolicyCatalog, ref string) (NativeApprovalPolicyOption, bool) {
	for _, option := range catalog.Approval {
		if option.PolicyRef == ref {
			return option, true
		}
	}
	return NativeApprovalPolicyOption{}, false
}

func advertisedSandboxPolicy(catalog NativePolicyCatalog, ref string) (NativeSandboxPolicyOption, bool) {
	for _, option := range catalog.Sandbox {
		if option.PolicyRef == ref {
			return option, true
		}
	}
	return NativeSandboxPolicyOption{}, false
}

func sameNativePolicyCatalog(first, second NativePolicyCatalog) bool {
	if first.CatalogRef != second.CatalogRef || len(first.Approval) != len(second.Approval) || len(first.Sandbox) != len(second.Sandbox) {
		return false
	}
	for i := range first.Approval {
		if first.Approval[i] != second.Approval[i] {
			return false
		}
	}
	for i := range first.Sandbox {
		if first.Sandbox[i] != second.Sandbox[i] {
			return false
		}
	}
	return true
}

func sameCapabilityCatalog(first, second CapabilityCatalog) bool {
	if first.CatalogRef != second.CatalogRef || len(first.Capabilities) != len(second.Capabilities) {
		return false
	}
	for i := range first.Capabilities {
		if first.Capabilities[i] != second.Capabilities[i] {
			return false
		}
	}
	return true
}

func sameCapabilityRecords(first, second []providersession.CapabilityRecord) bool {
	if len(first) != len(second) {
		return false
	}
	for i := range first {
		if first[i] != second[i] {
			return false
		}
	}
	return true
}

func cloneModelReasoningCatalog(catalog providersession.ModelReasoningCatalog) providersession.ModelReasoningCatalog {
	catalog.Options = append([]providersession.ModelReasoningOption(nil), catalog.Options...)
	return catalog
}

func cloneEffectivePolicy(policy providersession.EffectivePolicySnapshot) providersession.EffectivePolicySnapshot {
	policy.Capabilities = append([]providersession.CapabilityRecord(nil), policy.Capabilities...)
	return policy
}

func cloneNativePolicyCatalog(catalog NativePolicyCatalog) NativePolicyCatalog {
	catalog.Approval = append([]NativeApprovalPolicyOption(nil), catalog.Approval...)
	catalog.Sandbox = append([]NativeSandboxPolicyOption(nil), catalog.Sandbox...)
	return catalog
}

func cloneCapabilityCatalog(catalog CapabilityCatalog) CapabilityCatalog {
	catalog.Capabilities = append([]CapabilityOption(nil), catalog.Capabilities...)
	return catalog
}
