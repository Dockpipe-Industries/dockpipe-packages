// Package appserversupervisor owns the local lifecycle of one host-resident
// App Server child. It deliberately contains no provider protocol client.
package appserversupervisor

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

var (
	ErrAlreadyStarted  = errors.New("app server supervisor cannot restart a child")
	ErrNotStarted      = errors.New("app server supervisor has not started a child")
	ErrStartupShutdown = errors.New("shutdown interrupted app server startup")
	ErrStartupDeadline = errors.New("app server startup deadline expired")
	ErrKillDeadline    = errors.New("app server child did not exit after kill deadline")
)

const (
	hostPipeWaitDelay          = 5 * time.Second
	childExitObservationWindow = 25 * time.Millisecond
)

// DisconnectReason is a closed, safe classification. It never contains a
// child exit message, provider response, or transport payload.
type DisconnectReason string

const (
	DisconnectStartupFailure         DisconnectReason = "startup_failure"
	DisconnectStartupDeadline        DisconnectReason = "startup_deadline"
	DisconnectChildExit              DisconnectReason = "child_exit"
	DisconnectTransportClosed        DisconnectReason = "transport_closed"
	DisconnectMalformedInput         DisconnectReason = "malformed_transport"
	DisconnectLivenessDeadline       DisconnectReason = "liveness_deadline"
	DisconnectShutdown               DisconnectReason = "shutdown"
	DisconnectRequestDeadline        DisconnectReason = "request_deadline"
	DisconnectMalformedEnvelope      DisconnectReason = "malformed_envelope"
	DisconnectCorrelationMismatch    DisconnectReason = "correlation_mismatch"
	DisconnectProviderError          DisconnectReason = "provider_error"
	DisconnectInitializationRejected DisconnectReason = "initialization_rejected"
	DisconnectUnsupportedSchema      DisconnectReason = "unsupported_schema"
	DisconnectUnsupportedCapability  DisconnectReason = "unsupported_capability"
	DisconnectModelRerouted          DisconnectReason = "model_rerouted"
	DisconnectPolicyMismatch         DisconnectReason = "policy_mismatch"
	DisconnectLifecycleRejected      DisconnectReason = "lifecycle_rejected"
	DisconnectAccountNotice          DisconnectReason = "account_notice"
	DisconnectNativeDelegation       DisconnectReason = "native_delegation"
	DisconnectThreadClosed           DisconnectReason = "thread_closed"
	DisconnectThreadDeleted          DisconnectReason = "thread_deleted"
	DisconnectUnsupportedLifecycle   DisconnectReason = "unsupported_lifecycle_state"
	DisconnectUnsupportedEvent       DisconnectReason = "unsupported_event"
	DisconnectEventOrdering          DisconnectReason = "event_ordering"
	DisconnectDecisionRejected       DisconnectReason = "decision_rejected"
	DisconnectApprovalDenied         DisconnectReason = "approval_denied"
	DisconnectCancellationRejected   DisconnectReason = "cancellation_rejected"
	DisconnectPersistenceFailure     DisconnectReason = "persistence_failure"
	DisconnectAuditFailure           DisconnectReason = "audit_failure"
	DisconnectUnsafeConfiguration    DisconnectReason = "unsafe_configuration"
	DisconnectTransportOwnership     DisconnectReason = "transport_ownership"
)

// Deadlines bound the supervisor itself. They are not a substitute for future
// native workspace-write, writable-root, network, or review policy on turns.
type Deadlines struct {
	Startup  time.Duration
	Shutdown time.Duration
	Kill     time.Duration
	Liveness time.Duration
	Request  time.Duration
}

func (d Deadlines) validate() error {
	if d.Startup <= 0 || d.Shutdown <= 0 || d.Kill <= 0 || d.Liveness <= 0 || d.Request <= 0 {
		return errors.New("startup, shutdown, kill, liveness, and request deadlines must be positive")
	}
	for _, value := range []time.Duration{d.Startup, d.Shutdown, d.Kill, d.Liveness, d.Request} {
		if value > maxSupervisorDeadline {
			return errors.New("supervisor deadlines must be bounded")
		}
	}
	return nil
}

// Child is the sole process instance owned by a Supervisor. Its streams remain
// private: CAS-03 only observes JSONL framing and never exposes or stores data.
type Child interface {
	Stdin() io.WriteCloser
	Stdout() io.ReadCloser
	Wait() error
	Kill() error
}

// Launcher starts a direct host child. It must honor ctx during startup and
// must not start a listener, shell, or fallback process.
type Launcher interface {
	Start(context.Context) (Child, error)
	validateLaunch() error
}

// HostLauncher starts one executable directly with inherited host placement.
// It deliberately does not invoke a shell and discards stderr rather than
// retaining provider output.
type HostLauncher struct {
	Executable     string
	Args           []string
	ReadOnly       bool
	StableWire     bool
	inspectionOnly bool
	inspectSection InspectionSection
	detachedReview *LifecyclePolicy
}

func (l HostLauncher) validateLaunch() error {
	if l.detachedReview != nil && (!l.StableWire || !l.ReadOnly || l.inspectionOnly || l.detachedReview.validate() != nil ||
		l.detachedReview.Sandbox != providerSandboxReadOnly) {
		return errors.New("detached review requires a read-only launch")
	}
	if strings.TrimSpace(l.Executable) != l.Executable || l.Executable == "" || len(l.Executable) > maxLocalPathBytes {
		return errors.New("direct codex executable is required")
	}
	name := strings.ToLower(filepath.Base(l.Executable))
	if !allowedCodexTarget(l.Executable) {
		return errors.New("only the direct codex app-server executable is permitted")
	}
	if isShell(name) || len(l.Args) != 2 || l.Args[0] != "app-server" || l.Args[1] != "--stdio" {
		return errors.New("only direct app-server stdio launch is permitted")
	}
	return nil
}

func (l HostLauncher) Start(ctx context.Context) (Child, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if err := l.validateLaunch(); err != nil {
		return nil, err
	}
	args := append([]string(nil), l.Args...)
	var disabledFeatures []string
	if l.StableWire {
		disabledFeatures = delegationFeatures
		args = append(args, "--strict-config", "-c", `sandbox_workspace_write.exclude_slash_tmp=true`, "-c", `sandbox_workspace_write.exclude_tmpdir_env_var=true`)
	}
	if l.ReadOnly || l.inspectionOnly {
		disabledFeatures = readOnlyFeatures()
		args = append(args, readOnlyLaunchOptions...)
		if l.ReadOnly && !l.inspectionOnly {
			args = append(args, "-c", `mcp_servers={}`, "-c", `plugins={}`)
			restricted, err := restrictPromptServers(args)
			if err != nil {
				return nil, err
			}
			args = restricted
		}
	}
	for _, feature := range disabledFeatures {
		// Inherit the matching metadata setting without enabling it.
		// A read-only worker always gets every restriction.
		if l.inspectionOnly && !l.ReadOnly && l.inspectSection.inheritsFeature(feature) {
			continue
		}
		args = append(args, "-c", "features."+feature+"=false")
	}
	if l.detachedReview != nil {
		args = append(args, detachedReviewOptions(*l.detachedReview)...)
	}
	executable, environment, err := checkedHostLaunch(l.Executable)
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(executable, args...)
	if l.detachedReview != nil {
		cmd.Dir = l.detachedReview.Workspace
	}
	cmd.Env = environment
	// Bound Wait when a command shim exits but leaves a descendant holding the
	// private stdio handles. This affects only post-exit pipe drainage.
	cmd.WaitDelay = hostPipeWaitDelay
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	// Own the read end independently so cmd.Wait cannot discard a final frame.
	stdout, writer, err := os.Pipe()
	if err != nil {
		_ = stdin.Close()
		return nil, err
	}
	defer writer.Close()
	cmd.Stdout = writer
	cmd.Stderr = io.Discard
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = stdout.Close()
		return nil, err
	}
	return commandChild{cmd: cmd, stdin: stdin, stdout: stdout}, nil
}

func isShell(executable string) bool {
	switch strings.ToLower(strings.TrimSpace(executable)) {
	case "bash", "bash.exe", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "sh", "sh.exe":
		return true
	default:
		return false
	}
}

type commandChild struct {
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	stdout io.ReadCloser
}

func (c commandChild) Stdin() io.WriteCloser { return c.stdin }
func (c commandChild) Stdout() io.ReadCloser { return c.stdout }
func (c commandChild) Wait() error           { return c.cmd.Wait() }
func (c commandChild) Kill() error           { return c.cmd.Process.Kill() }

// ShutdownRecord records bounded graceful shutdown and kill escalation without
// preserving child output or protocol data.
type ShutdownRecord struct {
	RequestedAt     time.Time
	GraceExpiredAt  time.Time
	KillRequestedAt time.Time
	ExitedAt        time.Time
	Forced          bool
	ExitSuccessful  bool
	NoChild         bool
}

type launchResult struct {
	child Child
	err   error
}

// Supervisor projects its process lifecycle as provider-neutral state events.
// It owns exactly one child and never retries, resumes, replays, or falls back.
type Supervisor struct {
	session        providersession.SessionRef
	launcher       Launcher
	deadlines      Deadlines
	initialization InitializationConfig
	events         chan providersession.Event
	store          SnapshotStore
	audit          *auditJournal

	mu                     sync.RWMutex
	lifecycleMu            lifecycleGate
	started                bool
	startupCancel          context.CancelCauseFunc
	initialized            bool
	state                  providersession.State
	sequence               uint64
	child                  Child
	stdin                  io.WriteCloser
	stdout                 io.ReadCloser
	client                 *protocolClient
	initializationInfo     InitializationInfo
	pendingInitialization  *InitializationInfo
	modelCatalog           *providersession.ModelReasoningCatalog
	imageModels            map[string]bool
	defaultModel           string
	nativePolicyCatalog    *NativePolicyCatalog
	capabilityCatalog      *CapabilityCatalog
	effectivePolicy        *providersession.EffectivePolicySnapshot
	nativePoliciesSelected bool
	capabilitiesSelected   bool
	processRef             string
	connectionRef          string
	recoveryEvidence       string
	lifecycle              lifecycleState
	lastNotification       string
	orderingContext        string
	configurationWarning   noticeState
	skillsChanged          noticeState
	remoteStatus           remoteStatusNotice
	sessionWarning         noticeState
	threadWarningShown     bool
	guardianWarningShown   bool
	windowsWarning         noticeState
	windowsSetupSuccess    noticeState
	windowsSetupFailure    noticeState
	mcpStartup             mcpStartupProgress
	deprecationNotice      noticeState
	activitySink           func(TransientActivity)
	turnWrittenSink        func(string)
	terminalSink           func(string)
	completedTurnText      string
	completedTurnTextRef   providersession.Correlation
	waitDone               chan struct{}
	record                 ShutdownRecord

	published           atomic.Uint64
	publication         sync.Mutex
	advanced            chan struct{}
	publishing          *AuditRecord
	auditFailed         bool
	operationAudits     sync.WaitGroup
	disconnectOnce      sync.Once
	modelRerouted       bool
	disconnectPublished chan struct{}
	shutdownOnce        sync.Once
	shutdownDone        chan struct{}
	shutdownErr         error
	shutdownBudgetMu    sync.Mutex
	shutdownBy          time.Time
	shutdownWake        chan struct{}
}

// DurableIdentity supplies package-owned opaque references that remain unique
// across short-lived consumer processes. It carries no provider or prompt
// data; recovery still requires a separately persisted verified-idle snapshot.
type DurableIdentity struct {
	RecoveryEvidence     string
	ProcessIncarnationID string
	ConnectionID         string
}

var supervisorReferences atomic.Uint64

// New constructs a supervisor for an opaque session reference supplied by a
// future adapter. No provider session/thread lifecycle is started here.
func New(session providersession.SessionRef, launcher Launcher, deadlines Deadlines, initialization InitializationConfig) (*Supervisor, error) {
	return NewWithStores(session, launcher, deadlines, initialization, nil, nil)
}

// NewWithSnapshotStore keeps CAS-09 recovery state owned by this package.
// For recovery across supervisors, use NewWithStores with a shared AuditStore. The
// supplied store receives only bounded snapshot bytes produced below; it never
// receives protocol frames or provider payloads.
func NewWithSnapshotStore(session providersession.SessionRef, launcher Launcher, deadlines Deadlines, initialization InitializationConfig, store SnapshotStore) (*Supervisor, error) {
	return NewWithStores(session, launcher, deadlines, initialization, store, nil)
}

// NewWithStores keeps both CAS-09 recovery and CAS-10 audit evidence inside
// this package. AuditStore receives only bounded safe projections.
func NewWithStores(session providersession.SessionRef, launcher Launcher, deadlines Deadlines, initialization InitializationConfig, store SnapshotStore, auditStore AuditStore) (*Supervisor, error) {
	reference := supervisorReferences.Add(1)
	return newWithStoresAndIdentity(session, launcher, deadlines, initialization, store, auditStore, DurableIdentity{
		RecoveryEvidence:     "recovery-" + strconv.FormatUint(reference, 10),
		ProcessIncarnationID: "process-" + strconv.FormatUint(reference, 10),
		ConnectionID:         "connection-" + strconv.FormatUint(reference, 10),
	})
}

// NewWithStoresAndIdentity is the durable consumer constructor. Callers must
// derive the opaque identity from package state, never provider payloads.
func NewWithStoresAndIdentity(session providersession.SessionRef, launcher Launcher, deadlines Deadlines, initialization InitializationConfig, store SnapshotStore, auditStore AuditStore, identity DurableIdentity) (*Supervisor, error) {
	return newWithStoresAndIdentity(session, launcher, deadlines, initialization, store, auditStore, identity)
}

func newWithStoresAndIdentity(session providersession.SessionRef, launcher Launcher, deadlines Deadlines, initialization InitializationConfig, store SnapshotStore, auditStore AuditStore, identity DurableIdentity) (*Supervisor, error) {
	if err := validateSupervisorSession(session); err != nil {
		return nil, err
	}
	if launcher == nil {
		return nil, errors.New("host launcher is required")
	}
	if err := launcher.validateLaunch(); err != nil {
		return nil, err
	}
	if err := deadlines.validate(); err != nil {
		return nil, err
	}
	if err := initialization.validate(); err != nil {
		return nil, err
	}
	if !safeEvidence(identity.RecoveryEvidence) || !validID(identity.ProcessIncarnationID) || !validID(identity.ConnectionID) || identity.ProcessIncarnationID == identity.ConnectionID {
		return nil, errors.New("safe durable supervisor identity is required")
	}
	return &Supervisor{
		session:             session,
		launcher:            launcher,
		deadlines:           deadlines,
		initialization:      initialization,
		store:               store,
		audit:               newAuditJournal(session, identity.RecoveryEvidence, auditStore),
		state:               providersession.StateReady,
		events:              make(chan providersession.Event, 16),
		processRef:          identity.ProcessIncarnationID,
		connectionRef:       identity.ConnectionID,
		recoveryEvidence:    identity.RecoveryEvidence,
		shutdownDone:        make(chan struct{}),
		shutdownWake:        make(chan struct{}, 1),
		disconnectPublished: make(chan struct{}),
		advanced:            make(chan struct{}),
	}, nil
}

// The journal serializes writes. A filesystem sync may ignore cancellation,
// so detach the wait on timeout and close the supervisor to further delivery.
func (s *Supervisor) persistRecord(ctx context.Context, record AuditRecord) bool {
	if s.audit == nil || ctx.Err() != nil {
		return false
	}
	result := make(chan error, 1)
	go func() {
		result <- s.audit.append(ctx, record)
	}()
	select {
	case err := <-result:
		return err == nil && ctx.Err() == nil
	case <-ctx.Done():
		return false
	}
}

func (s *Supervisor) auditOperation(operation, outcome, lifecycle, summary string, correlation providersession.Correlation, started time.Time) bool {
	return s.auditOperationContext(context.Background(), operation, outcome, lifecycle, summary, correlation, started)
}

func (s *Supervisor) auditOperationContext(parent context.Context, operation, outcome, lifecycle, summary string, correlation providersession.Correlation, started time.Time) bool {
	ctx, cancel := context.WithTimeout(parent, s.deadlines.Request)
	defer cancel()
	if s.audit == nil {
		s.auditFailure()
		return false
	}
	// Disconnect closes admission under the same lock before waiting for
	// every admitted operation to finish or invalidate the audit stream.
	s.mu.RLock()
	if s.state == providersession.StateDisconnected {
		s.mu.RUnlock()
		return false
	}
	s.operationAudits.Add(1)
	defer s.operationAudits.Done()
	record := AuditRecord{Version: auditSchemaVersion, Operation: operation, Outcome: outcome, Lifecycle: lifecycle, Summary: summary, Session: s.session, Correlation: correlation, Progress: auditProgress(s.sequence), Latency: auditLatency(started)}
	s.mu.RUnlock()
	if !s.persistRecord(ctx, record) {
		s.auditFailure()
		return false
	}
	return true
}

// Sequencing is reserved while holding mu. Wait for earlier reservations
// without holding the state lock during persistence or delivery.
func (s *Supervisor) publishOrdered(event providersession.Event, operation, outcome, lifecycle string, beforeDelivery func() DisconnectReason) DisconnectReason {
	return s.publishOrderedContext(context.Background(), event, operation, outcome, lifecycle, beforeDelivery)
}

func (s *Supervisor) publishOrderedContext(parent context.Context, event providersession.Event, operation, outcome, lifecycle string, beforeDelivery func() DisconnectReason) DisconnectReason {
	return s.publishOrderedEvent(parent, event, operation, outcome, lifecycle, beforeDelivery, nil)
}

// publishOrderedEvent carries completed text privately until the completion
// can be queued. Auditing or reserving an event never exposes its text.
func (s *Supervisor) publishOrderedEvent(parent context.Context,
	event providersession.Event,
	operation string,
	outcome string,
	lifecycle string,
	beforeDelivery func() DisconnectReason,
	completedText *string,
) DisconnectReason {
	ctx, cancel := context.WithTimeout(parent, s.deadlines.Request)
	defer cancel()

	// Only the owner of the next sequence may persist. Leave the delivery
	// gate available for terminal failures while waiting on external I/O.
	s.publication.Lock()
	for !s.auditFailed && event.Sequence > s.published.Load()+1 {
		advanced := s.advanced
		s.publication.Unlock()
		select {
		case <-advanced:
		case <-ctx.Done():
			s.auditFailure()
			return DisconnectAuditFailure
		}
		s.publication.Lock()
	}
	if s.auditFailed || event.Sequence <= s.published.Load() {
		s.publication.Unlock()
		return DisconnectAuditFailure
	}
	record := AuditRecord{Version: auditSchemaVersion, EventSequence: event.Sequence, Operation: operation, Outcome: outcome, Lifecycle: lifecycle, Summary: event.Summary, Session: event.Session, Correlation: event.Correlation, Progress: auditProgress(event.Sequence), Latency: "none"}
	s.publishing = &record
	s.publication.Unlock()
	if !s.persistRecord(ctx, record) {
		if event.Kind == providersession.EventRecoveryRequired {
			s.publication.Lock()
			if !s.auditFailed {
				s.deliverTerminal(event)
				s.advanceLocked(event.Sequence)
			}
			s.publication.Unlock()
		} else {
			s.auditFailure()
		}
		return DisconnectAuditFailure
	}
	if beforeDelivery != nil {
		if reason := beforeDelivery(); reason != "" {
			s.failDelivery(reason)
			return reason
		}
	}
	return s.deliverOrdered(ctx, event, completedText)
}

func (s *Supervisor) deliverOrdered(ctx context.Context, event providersession.Event, completedText *string) DisconnectReason {
	for {
		s.publication.Lock()
		if s.auditFailed {
			s.publication.Unlock()
			return DisconnectAuditFailure
		}
		if event.State == providersession.StateDisconnected || event.Kind == providersession.EventRecoveryRequired {
			s.deliverTerminal(event)
			s.advanceLocked(event.Sequence)
			s.publication.Unlock()
			return ""
		}
		if ctx.Err() != nil {
			s.publication.Unlock()
			s.auditFailure()
			return DisconnectAuditFailure
		}
		s.mu.Lock()
		starting := event.Summary == "initialized" && s.started
		if starting && (s.client == nil || s.pendingInitialization == nil || s.state == providersession.StateDisconnected) {
			s.mu.Unlock()
			s.publication.Unlock()
			s.failDelivery(DisconnectShutdown)
			return DisconnectShutdown
		}
		if ctx.Err() != nil {
			s.mu.Unlock()
			s.publication.Unlock()
			s.auditFailure()
			return DisconnectAuditFailure
		}
		staleIdle := event.Summary == "thread_idle" && (s.lifecycle.startPending || s.lifecycle.active)
		// Reserve one slot so a terminal event never evicts sequenced progress.
		if !staleIdle && len(s.events) < cap(s.events)-1 {
			select {
			case s.events <- event:
				// An observer of Ready must see the initialized client, while
				// no caller can enter the lifecycle before durable publication.
				if starting {
					s.initializationInfo = *s.pendingInitialization
					s.pendingInitialization = nil
					s.initialized = true
				}
				if completedText != nil {
					// A receiver can consume the text only after the
					// corresponding completion entered the event queue.
					s.completedTurnText = *completedText
					s.completedTurnTextRef = event.Correlation
				}
				s.mu.Unlock()
				s.advanceLocked(event.Sequence)
				s.publication.Unlock()
				return ""
			default:
			}
		}
		s.mu.Unlock()
		s.publication.Unlock()
		if staleIdle {
			s.failDelivery(DisconnectPersistenceFailure)
			return DisconnectPersistenceFailure
		}
		// Retry without holding either lock so terminal failures remain deliverable.
		select {
		case <-ctx.Done():
			s.auditFailure()
			return DisconnectAuditFailure
		case <-time.After(time.Millisecond):
		}
	}
}

func (s *Supervisor) advanceLocked(sequence uint64) {
	s.publishing = nil
	s.published.Store(sequence)
	close(s.advanced)
	s.advanced = make(chan struct{})
}

// Only the publication owner sends to events. Normal delivery always
// leaves room for one final projection, even with a stalled consumer.
func (s *Supervisor) deliverTerminal(event providersession.Event) {
	select {
	case s.events <- event:
	default:
	}
}

func (s *Supervisor) publish(event providersession.Event, operation, outcome, lifecycle string) bool {
	return s.publishOrdered(event, operation, outcome, lifecycle, nil) == ""
}

func (s *Supervisor) auditFailure() {
	s.failDelivery(DisconnectAuditFailure)
}

func (s *Supervisor) failDelivery(reason DisconnectReason) {
	s.publication.Lock()
	defer s.publication.Unlock()
	if s.auditFailed {
		return
	}
	s.auditFailed = true
	sequence := s.published.Load() + 1
	pending := s.publishing
	// This terminal projection invalidates the stream at its next unread
	// position. The durable journal has an independent committed cursor.
	s.mu.Lock()
	s.state = providersession.StateDisconnected
	s.clearPrivateStateLocked()
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: sequence,
		OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventStateChanged,
		State: providersession.StateDisconnected, Summary: string(reason),
	}
	s.mu.Unlock()
	s.startShutdown()
	s.deliverTerminal(event)
	s.advanceLocked(sequence)
	if pending != nil && s.audit != nil {
		go s.recordDeliveryFailure(*pending, event)
	}
}

// Best effort only. Never delay cleanup or the terminal notification on a
// second write to a journal that may itself be the source of the failure.
func (s *Supervisor) recordDeliveryFailure(record AuditRecord, terminal providersession.Event) {
	ctx, cancel := context.WithTimeout(context.Background(), s.deadlines.Request)
	defer cancel()
	record.EventSequence = 0
	record.Outcome = "failed"
	if err := s.audit.append(ctx, record); err != nil {
		return
	}
	// The original save may have failed before or after installation.
	// Once the marker succeeds, the journal has serialized both attempts.
	s.audit.mu.Lock()
	record.EventSequence = s.audit.document.LastEvent + 1
	s.audit.mu.Unlock()
	record.Progress = auditProgress(record.EventSequence)
	record.Operation, record.Lifecycle, record.Summary = "disconnect", "disconnected", terminal.Summary
	record.Correlation = providersession.Correlation{}
	_ = s.audit.append(ctx, record)
}

// Events contains state projections only. It carries no raw child data.
func (s *Supervisor) Events() <-chan providersession.Event { return s.events }

func (s *Supervisor) State() providersession.State {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.state
}

// ModelRerouted reports the first disconnect cause even if the caller's
// turn request finished before the disconnect event reached its consumer.
func (s *Supervisor) ModelRerouted() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.modelRerouted
}

func (s *Supervisor) ShutdownRecord() ShutdownRecord {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.record
}

// Initialization returns the bounded, allow-listed initialization projection.
// It is empty until the supervisor has completed initialize/initialized.
func (s *Supervisor) Initialization() InitializationInfo {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.initializationInfo
}

// CompletedTurnText returns the last available committed result once, even
// after child exit. Use CompletedTurnTextFor to match a specific completion.
func (s *Supervisor) CompletedTurnText() (string, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.consumeCompletedTurnTextLocked()
}

// CompletedTurnTextFor consumes the bounded final text only when correlation
// identifies its committed completion event. Text stays out of audit, events,
// and recovery records. A mismatch leaves the result available for its owner.
func (s *Supervisor) CompletedTurnTextFor(correlation providersession.Correlation) (string, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if correlation != s.completedTurnTextRef {
		return "", false
	}
	return s.consumeCompletedTurnTextLocked()
}

func (s *Supervisor) consumeCompletedTurnTextLocked() (string, bool) {
	if s.completedTurnTextRef == (providersession.Correlation{}) || s.lifecycle.active {
		return "", false
	}
	text := s.completedTurnText
	s.completedTurnText = ""
	s.completedTurnTextRef = providersession.Correlation{}
	return text, true
}

// RecoveryEvidence is an opaque reference only. It is usable after a safe
// idle snapshot has been committed; it carries no session content itself.
func (s *Supervisor) RecoveryEvidence() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.recoveryEvidence
}

// Start launches one child under a bounded startup context. A later Start is
// rejected, including after failure, so no active work can be replayed.
func (s *Supervisor) Start(ctx context.Context) error {
	if !s.reserveStartup() {
		return ErrAlreadyStarted
	}
	return s.startReserved(ctx, true)
}

func (s *Supervisor) reserveStartup() bool {
	s.mu.Lock()
	if s.started || s.state == providersession.StateDisconnected {
		s.mu.Unlock()
		return false
	}
	s.started = true
	s.mu.Unlock()
	return true
}

func (s *Supervisor) startReserved(ctx context.Context, emitReady bool) error {
	parent, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	startupCtx, cancel := context.WithTimeout(parent, s.deadlines.Startup)
	defer cancel()
	s.mu.Lock()
	if s.state == providersession.StateDisconnected {
		s.record.NoChild = true
		s.mu.Unlock()
		return ErrStartupShutdown
	}
	s.startupCancel = stop
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		s.startupCancel = nil
		s.mu.Unlock()
	}()

	launched := make(chan launchResult, 1)
	go func() {
		child, err := s.launcher.Start(startupCtx)
		if child == nil {
			s.mu.Lock()
			s.record.NoChild = true
			s.mu.Unlock()
		}
		launched <- launchResult{child: child, err: err}
	}()

	select {
	case result := <-launched:
		if startupCtx.Err() != nil {
			if result.child != nil {
				go reapChild(result.child)
			}
			return s.startupFailure(startupCtx)
		}
		if result.err != nil || result.child == nil {
			if result.child != nil {
				go reapChild(result.child)
			}
			s.disconnect(DisconnectStartupFailure)
			if result.err != nil {
				return fmt.Errorf("start app server child: %w", result.err)
			}
			return errors.New("start app server child: launcher returned no child")
		}
		stdin, stdout := result.child.Stdin(), result.child.Stdout()
		if stdin == nil || stdout == nil {
			if stdin != nil {
				_ = stdin.Close()
			}
			go reapChild(result.child)
			s.disconnect(DisconnectStartupFailure)
			return errors.New("start app server child: private stdio is required")
		}
		s.mu.Lock()
		if s.state == providersession.StateDisconnected || startupCtx.Err() != nil {
			s.mu.Unlock()
			go reapChild(result.child)
			return s.startupFailure(startupCtx)
		}
		s.child, s.stdin, s.stdout = result.child, stdin, stdout
		s.waitDone = make(chan struct{})
		waitDone := s.waitDone
		notificationHandler := s.handleNotification
		requestHandler := s.handleServerRequest
		if s.initialization.inspectionOnly {
			notificationHandler = inspectionNotifications()
			requestHandler = nil
			if s.initialization.threadAction != nil {
				notificationHandler = s.initialization.threadAction.handleNotification
			}
		}
		client := newProtocolClientWithHandlers(stdin, stdout, s.deadlines.Liveness, func(reason DisconnectReason) {
			if reason == DisconnectRequestDeadline && errors.Is(startupCtx.Err(), context.DeadlineExceeded) {
				reason = DisconnectStartupDeadline
			}
			s.fail(reason)
		}, notificationHandler, requestHandler, s.initialization.StableWire)
		s.client = client
		s.mu.Unlock()
		go s.waitForChild(result.child, waitDone, client.readDone)
		info, err := client.initialize(startupCtx, s.deadlines.Request, s.initialization)
		if startupCtx.Err() != nil {
			return s.startupFailure(startupCtx)
		}
		if err != nil {
			s.fail(client.failureReason())
			return errors.New("app server initialization did not complete")
		}
		if emitReady {
			s.mu.Lock()
			if s.client != client || s.state == providersession.StateDisconnected {
				s.mu.Unlock()
				return errors.New("app server disconnected during initialization")
			}
			s.pendingInitialization = &info
			s.mu.Unlock()
			if s.emitContext(startupCtx, providersession.StateReady, "initialized", "initialization", "completed") {
				// Ready was committed under the state lock. Subsequent cancellation
				// or shutdown belongs to the live session.
				return nil
			}
			if startupCtx.Err() != nil {
				return s.startupFailure(startupCtx)
			}
			return errors.New("app server audit journal failed during initialization")
		}
		s.mu.Lock()
		if startupCtx.Err() != nil {
			s.mu.Unlock()
			return s.startupFailure(startupCtx)
		}
		if s.state == providersession.StateDisconnected {
			s.mu.Unlock()
			return errors.New("app server disconnected during initialization")
		}
		// Recovery validates its own snapshot before emitting readiness.
		s.initializationInfo = info
		s.initialized = true
		s.mu.Unlock()
		return nil
	case <-startupCtx.Done():
		go reapLateLaunch(launched)
		return s.startupFailure(startupCtx)
	}
}

func (s *Supervisor) startupFailure(ctx context.Context) error {
	if errors.Is(context.Cause(ctx), ErrStartupShutdown) {
		return ErrStartupShutdown
	}
	s.mu.Lock()
	s.state = providersession.StateDisconnected
	s.mu.Unlock()
	go s.disconnect(DisconnectStartupDeadline)
	return ErrStartupDeadline
}

func reapLateLaunch(launched <-chan launchResult) {
	result := <-launched
	if result.child == nil {
		return
	}
	reapChild(result.child)
}

func reapChild(child Child) {
	if stdout := child.Stdout(); stdout != nil {
		_ = stdout.Close()
	}
	if stdin := child.Stdin(); stdin != nil {
		_ = stdin.Close()
	}
	_ = child.Kill()
	_ = child.Wait()
}

func (s *Supervisor) waitForChild(child Child, waitDone chan struct{}, readDone <-chan struct{}) {
	waitErr := child.Wait()
	s.mu.Lock()
	s.record.ExitSuccessful = waitErr == nil
	if s.record.ExitedAt.IsZero() {
		s.record.ExitedAt = time.Now().UTC()
	}
	s.mu.Unlock()
	close(waitDone)
	if _, native := child.(commandChild); native {
		select {
		case <-readDone:
		case <-time.After(hostPipeWaitDelay):
		}
	}
	s.fail(DisconnectChildExit)
}

func (s *Supervisor) fail(reason DisconnectReason) {
	if reason == DisconnectTransportClosed && s.childExitedWithinObservationWindow() {
		reason = DisconnectChildExit
	}
	s.disconnect(reason)
	s.startShutdown()
}

// childExitedWithinObservationWindow distinguishes the owned process exiting
// from a still-live child whose stdout alone closed. It observes only the
// existing Wait completion signal and never reads child output or retries.
func (s *Supervisor) childExitedWithinObservationWindow() bool {
	s.mu.RLock()
	waitDone := s.waitDone
	s.mu.RUnlock()
	if waitDone == nil {
		return false
	}
	select {
	case <-waitDone:
		return true
	case <-time.After(childExitObservationWindow):
		return false
	}
}

// Shutdown immediately projects Disconnected and closes private stdin. A caller
// deadline shortens grace and reap waits, including an already-running shutdown.
// It never sends a provider request.
func (s *Supervisor) Shutdown(ctx context.Context) error {
	result := make(chan error, 1)
	var accepted atomic.Bool
	go func() {
		s.mu.RLock()
		started := s.started
		s.mu.RUnlock()
		if !started {
			result <- ErrNotStarted
			return
		}
		accepted.Store(true)
		if ctx.Err() != nil {
			s.limitShutdown(time.Now())
		} else if deadline, ok := ctx.Deadline(); ok {
			s.limitShutdown(deadline)
		}
		s.disconnect(DisconnectShutdown)
		s.startShutdown()
		<-s.shutdownDone
		s.mu.RLock()
		err := s.shutdownErr
		s.mu.RUnlock()
		result <- err
	}()
	select {
	case err := <-result:
		return err
	case <-ctx.Done():
		if accepted.Load() {
			s.limitShutdown(time.Now())
		}
		return ctx.Err()
	}
}

// limitShutdown only tightens the shared budget; later callers cannot extend a
// previous Stop deadline. Wakeups do not depend on an active shutdown phase.
func (s *Supervisor) limitShutdown(deadline time.Time) {
	s.shutdownBudgetMu.Lock()
	if !s.shutdownBy.IsZero() && !deadline.Before(s.shutdownBy) {
		s.shutdownBudgetMu.Unlock()
		return
	}
	s.shutdownBy = deadline
	s.shutdownBudgetMu.Unlock()
	select {
	case s.shutdownWake <- struct{}{}:
	default:
	}
}

// awaitShutdownPhase returns true only for confirmed child exit. Grace uses at
// most half of the remaining caller budget; reap reserves a small return margin.
// Each phase deadline can only move earlier when another caller tightens Stop.
func (s *Supervisor) awaitShutdownPhase(waitDone <-chan struct{}, duration time.Duration, grace bool) bool {
	phaseBy := time.Now().Add(duration)
	for {
		select {
		case <-waitDone:
			return true
		default:
		}
		s.shutdownBudgetMu.Lock()
		budgetBy := s.shutdownBy
		s.shutdownBudgetMu.Unlock()
		if !budgetBy.IsZero() {
			remaining := time.Until(budgetBy)
			shortened := budgetBy
			if grace {
				shortened = time.Now().Add(remaining / 2)
			} else if remaining > 0 {
				margin := min(25*time.Millisecond, remaining/10)
				shortened = budgetBy.Add(-margin)
			}
			if shortened.Before(phaseBy) {
				phaseBy = shortened
			}
		}
		timer := time.NewTimer(time.Until(phaseBy))
		select {
		case <-waitDone:
			timer.Stop()
			return true
		case <-timer.C:
			select {
			case <-waitDone:
				return true
			default:
				return false
			}
		case <-s.shutdownWake:
			timer.Stop()
		}
	}
}

// WaitDisconnect is the storage barrier for callers removing the attempt
// directory after Shutdown. Confirmed child exit alone does not imply that
// the final audit write has finished. Keep the directory on any failure.
func (s *Supervisor) WaitDisconnect(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-s.disconnectPublished:
		s.publication.Lock()
		defer s.publication.Unlock()
		if s.auditFailed {
			return errors.New("disconnect audit is not confirmed")
		}
		return nil
	}
}

func (s *Supervisor) disconnect(reason DisconnectReason) {
	s.disconnectOnce.Do(func() {
		s.mu.Lock()
		if reason == DisconnectShutdown && s.startupCancel != nil {
			s.startupCancel(ErrStartupShutdown)
		}
		if s.child != nil && s.record.RequestedAt.IsZero() {
			s.record.RequestedAt = time.Now().UTC()
		}
		stdin, stdout := s.stdin, s.stdout
		s.stdin, s.stdout = nil, nil
		s.client = nil
		s.modelRerouted = reason == DisconnectModelRerouted
		s.clearPrivateStateLocked()
		s.state = providersession.StateDisconnected
		s.sequence++
		event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: time.Now().UTC(), Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateDisconnected, Summary: string(reason)}
		s.mu.Unlock()
		if stdin != nil {
			_ = stdin.Close()
		}
		if stdout != nil {
			_ = stdout.Close()
		}
		s.startShutdown()
		go func() {
			defer close(s.disconnectPublished)
			s.operationAudits.Wait()
			s.publish(event, "disconnect", "failed", "disconnected")
		}()
	})
}

func (s *Supervisor) clearPrivateStateLocked() {
	s.pendingInitialization = nil
	if s.lifecycle.pending != nil && s.lifecycle.pending.timer != nil {
		s.lifecycle.pending.timer.Stop()
	}
	if s.lifecycle.cancellation != nil && s.lifecycle.cancellation.timer != nil {
		s.lifecycle.cancellation.timer.Stop()
	}
	s.lifecycle.clearReview()
	s.lifecycle = lifecycleState{}
	s.mcpStartup = mcpStartupProgress{}
	if s.completedTurnTextRef == (providersession.Correlation{}) {
		s.completedTurnText = ""
	}
}

func (s *Supervisor) emit(state providersession.State, summary, operation, outcome string) bool {
	return s.emitContext(context.Background(), state, summary, operation, outcome)
}

func (s *Supervisor) emitContext(ctx context.Context, state providersession.State, summary, operation, outcome string) bool {
	s.mu.Lock()
	if s.state == providersession.StateDisconnected {
		s.mu.Unlock()
		return false
	}
	s.state = state
	s.sequence++
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: time.Now().UTC(), Session: s.session, Kind: providersession.EventStateChanged, State: state, Summary: summary}
	s.mu.Unlock()
	return s.publishOrderedContext(ctx, event, operation, outcome, auditLifecycle(state), nil) == ""
}

// emitProgress projects a bounded, provider-neutral event. Its correlation is
// composed only from supervisor-owned process/connection references and the
// opaque lifecycle identifiers already held privately by the supervisor.
func (s *Supervisor) emitProgress(summary string, correlation providersession.Correlation) bool {
	s.mu.Lock()
	if s.state == providersession.StateDisconnected {
		s.mu.Unlock()
		return false
	}
	s.sequence++
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: time.Now().UTC(), Session: s.session, Kind: providersession.EventProgress, Correlation: correlation, Summary: summary}
	s.mu.Unlock()
	return s.publish(event, "event", "completed", auditLifecycle(s.State()))
}

func auditLifecycle(state providersession.State) string {
	switch state {
	case providersession.StateReady:
		return "ready"
	case providersession.StateRunning:
		return "running"
	case providersession.StateWaitingForApproval, providersession.StateWaitingForUserInput:
		return "waiting"
	case providersession.StateCompleted, providersession.StateCancelled, providersession.StateFailed:
		return "terminal"
	case providersession.StateDisconnected:
		return "disconnected"
	default:
		return "idle"
	}
}

func (s *Supervisor) startShutdown() {
	s.shutdownOnce.Do(func() {
		go func() {
			s.mu.Lock()
			child, stdin, waitDone := s.child, s.stdin, s.waitDone
			if child == nil || waitDone == nil {
				s.shutdownErr = nil
				s.mu.Unlock()
				close(s.shutdownDone)
				return
			}
			if s.record.RequestedAt.IsZero() {
				s.record.RequestedAt = time.Now().UTC()
			}
			s.mu.Unlock()

			if stdin != nil {
				_ = stdin.Close()
			}
			if s.awaitShutdownPhase(waitDone, s.deadlines.Shutdown, true) {
				s.finishShutdown(nil)
				return
			}

			s.mu.Lock()
			s.record.GraceExpiredAt = time.Now().UTC()
			s.record.KillRequestedAt = s.record.GraceExpiredAt
			s.record.Forced = true
			s.mu.Unlock()
			_ = child.Kill()
			if s.awaitShutdownPhase(waitDone, s.deadlines.Kill, false) {
				s.finishShutdown(nil)
			} else {
				s.finishShutdown(ErrKillDeadline)
			}
		}()
	})
}

func (s *Supervisor) finishShutdown(err error) {
	s.mu.Lock()
	s.shutdownErr = err
	s.mu.Unlock()
	close(s.shutdownDone)
}
