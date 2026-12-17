package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

// CAS-10 audit evidence is deliberately a package-local, write-only
// projection. It is not an operation queue, recovery input, or replay log.
const (
	auditSchemaVersion  = 1
	maxAuditBytes       = 32 * 1024
	maxAuditRecords     = 64
	maxAuditSegments    = 3
	maxAuditRecordBytes = 2048
)

type AuditRecord struct {
	Version       int                         `json:"version"`
	Sequence      uint64                      `json:"sequence"`
	EventSequence uint64                      `json:"event_sequence,omitempty"`
	Operation     string                      `json:"operation"`
	Outcome       string                      `json:"outcome"`
	Lifecycle     string                      `json:"lifecycle_class"`
	Summary       string                      `json:"summary_class,omitempty"`
	Session       providersession.SessionRef  `json:"session"`
	Correlation   providersession.Correlation `json:"correlation,omitempty"`
	Progress      string                      `json:"progress_bucket,omitempty"`
	Latency       string                      `json:"latency_bucket,omitempty"`
}

type auditSegment struct {
	FirstSequence uint64        `json:"first_sequence"`
	LastSequence  uint64        `json:"last_sequence"`
	Records       []AuditRecord `json:"records"`
}

type auditDocument struct {
	Version    int                        `json:"version"`
	Evidence   string                     `json:"evidence"`
	Session    providersession.SessionRef `json:"session"`
	PriorEvent uint64                     `json:"prior_event_sequence"`
	LastEvent  uint64                     `json:"last_event_sequence"`
	Segments   []auditSegment             `json:"segments"`
}

// AuditStore is intentionally local to appserversupervisor. Implementations
// receive only the bounded audit document, never frames or payloads.
type AuditStore interface {
	Load(context.Context, string) ([]byte, error)
	Save(context.Context, string, []byte) error
}

// AuditInstallError means replacement succeeded but its directory durability
// could not be confirmed. A caller must not treat this as a pre-install failure.
type AuditInstallError struct{ Err error }

// Error reports the installation boundary without exposing storage paths.
func (e *AuditInstallError) Error() string {
	return "audit document installed without confirmed directory durability"
}

// Unwrap preserves the underlying directory durability error.
func (e *AuditInstallError) Unwrap() error { return e.Err }

// FileAuditStore atomically replaces a bounded package-owned audit document.
// The document itself retains a bounded sequence of immutable segments; a
// replacement never mutates an existing published document in place.
type FileAuditStore struct{ Root string }

func (f FileAuditStore) Load(ctx context.Context, evidence string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	path, err := f.path(evidence)
	if err != nil {
		return nil, err
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxAuditBytes+1))
	if err != nil || len(data) == 0 || len(data) > maxAuditBytes {
		return nil, errors.New("audit document is not bounded")
	}
	return data, nil
}

// Save installs the bounded document atomically and reports post-rename sync
// failures as AuditInstallError so journals can retain the installed cursor.
func (f FileAuditStore) Save(ctx context.Context, evidence string, data []byte) error {
	return f.save(ctx, evidence, data, SyncDirectory)
}

func (f FileAuditStore) save(ctx context.Context, evidence string, data []byte, syncDirectory func(string) error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if len(data) == 0 || len(data) > maxAuditBytes {
		return errors.New("audit document is not bounded")
	}
	var document auditDocument
	if json.Unmarshal(data, &document) != nil || document.validate(evidence, document.Session) != nil {
		return errors.New("audit document is unsafe")
	}
	path, err := f.path(evidence)
	if err != nil {
		return err
	}
	if err := MakeStoreDirectory(filepath.Dir(path)); err != nil {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".tmp-*")
	if err != nil {
		return err
	}
	temporary := file.Name()
	if _, err = file.Write(data); err == nil {
		err = file.Sync()
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		_ = os.Remove(temporary)
		return err
	}
	if err := os.Rename(temporary, path); err != nil {
		_ = os.Remove(temporary)
		return err
	}
	if err := syncDirectory(filepath.Dir(path)); err != nil {
		return &AuditInstallError{Err: err}
	}
	return nil
}

func (f FileAuditStore) path(evidence string) (string, error) {
	if strings.TrimSpace(f.Root) == "" || !safeEvidence(evidence) {
		return "", errors.New("safe audit store root and evidence are required")
	}
	sum := sha256.Sum256([]byte(evidence))
	return filepath.Join(filepath.Clean(f.Root), hex.EncodeToString(sum[:])+".audit.json"), nil
}

type memoryAuditStore struct {
	mu   sync.Mutex
	data map[string][]byte
}

func (m *memoryAuditStore) Load(_ context.Context, evidence string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	data, found := m.data[evidence]
	if !found {
		return nil, os.ErrNotExist
	}
	return append([]byte(nil), data...), nil
}

func (m *memoryAuditStore) Save(_ context.Context, evidence string, data []byte) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.data == nil {
		m.data = map[string][]byte{}
	}
	m.data[evidence] = append([]byte(nil), data...)
	return nil
}

type auditJournal struct {
	mu       sync.Mutex
	store    AuditStore
	evidence string
	session  providersession.SessionRef
	document auditDocument
}

func newAuditJournal(session providersession.SessionRef, evidence string, store AuditStore) *auditJournal {
	if store == nil {
		store = &memoryAuditStore{}
	}
	return &auditJournal{store: store, evidence: evidence, session: session}
}

// cloneAuditDocument prevents a rejected save from changing retained journal state.
func cloneAuditDocument(document auditDocument) auditDocument {
	document.Segments = slices.Clone(document.Segments)
	for index := range document.Segments {
		document.Segments[index].Records = slices.Clone(document.Segments[index].Records)
	}
	return document
}

func (j *auditJournal) append(ctx context.Context, record AuditRecord) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	if err := j.loadLocked(ctx); err != nil {
		return err
	}
	if err := record.validContent(j.session.Provider, true); err != nil {
		return err
	}
	if record.Session != j.session {
		return errors.New("audit record session is not current")
	}
	updated := cloneAuditDocument(j.document)
	record.Sequence = j.lastSequenceLocked() + 1
	if record.EventSequence != 0 {
		if record.EventSequence != updated.LastEvent+1 {
			return errors.New("audit event evidence is not contiguous")
		}
		updated.LastEvent = record.EventSequence
	}
	data, err := json.Marshal(record)
	if err != nil || len(data) == 0 || len(data) > maxAuditRecordBytes {
		return errors.New("audit record is unsafe")
	}
	if len(updated.Segments) == 0 || len(updated.Segments[len(updated.Segments)-1].Records) == maxAuditRecords {
		updated.Segments = append(updated.Segments, auditSegment{FirstSequence: record.Sequence})
	}
	segment := &updated.Segments[len(updated.Segments)-1]
	segment.Records = append(segment.Records, record)
	segment.LastSequence = record.Sequence
	encoded, err := json.Marshal(updated)
	protectedIdle := updated.recoverableIdleCursor()
	for err == nil && (len(encoded) > maxAuditBytes || len(updated.Segments) > maxAuditSegments) {
		if !updated.retireOldestRecord(protectedIdle) {
			return errors.New("audit retention cannot preserve idle continuation evidence")
		}
		encoded, err = json.Marshal(updated)
	}
	if err != nil || len(encoded) == 0 {
		return errors.New("audit journal rotation is not bounded")
	}
	if err := j.store.Save(ctx, j.evidence, encoded); err != nil {
		var installed *AuditInstallError
		if errors.As(err, &installed) {
			// The store installed these exact bytes. Retain their cursor even
			// though the caller must still observe the durability failure.
			j.document = updated
		}
		return err
	}
	j.document = updated
	return nil
}

// recoverableIdleCursor pins the idle event while persistence and shutdown
// records are appended. A later non-shutdown event invalidates that continuation.
func (d auditDocument) recoverableIdleCursor() uint64 {
	cursor := d.LastEvent
	var final *AuditRecord
	for segmentIndex := range d.Segments {
		for recordIndex := range d.Segments[segmentIndex].Records {
			record := &d.Segments[segmentIndex].Records[recordIndex]
			if record.EventSequence == cursor {
				final = record
			}
		}
	}
	if final == nil {
		return 0
	}
	if final.Summary == string(DisconnectShutdown) && final.Operation == "disconnect" && cursor > 1 {
		cursor--
	} else if final.Summary != "thread_idle" {
		return 0
	}
	for _, segment := range d.Segments {
		for _, record := range segment.Records {
			if record.EventSequence == cursor && record.Summary == "thread_idle" && record.Correlation.ProcessIncarnationID != "" && record.Correlation.ConnectionID != "" {
				return cursor
			}
		}
	}
	return 0
}

// retireOldestRecord trims only the safe prefix, even when idle shares a segment
// with older records. Gaps after the protected idle event are never introduced.
func (d *auditDocument) retireOldestRecord(protectedIdle uint64) bool {
	if len(d.Segments) == 0 {
		return false
	}
	segment := &d.Segments[0]
	record := segment.Records[0]
	if protectedIdle != 0 && record.EventSequence == protectedIdle {
		return false
	}
	if len(d.Segments) == 1 && len(segment.Records) == 1 {
		return false
	}
	if record.EventSequence != 0 {
		d.PriorEvent = record.EventSequence
	}
	if len(segment.Records) == 1 {
		d.Segments = slices.Clone(d.Segments[1:])
	} else {
		segment.Records = slices.Clone(segment.Records[1:])
		segment.FirstSequence = segment.Records[0].Sequence
	}
	return true
}

func (j *auditJournal) loadLocked(ctx context.Context) error {
	if j.document.Version != 0 {
		return nil
	}
	data, err := j.store.Load(ctx, j.evidence)
	if errors.Is(err, os.ErrNotExist) {
		j.document = auditDocument{Version: auditSchemaVersion, Evidence: j.evidence, Session: j.session}
		return nil
	}
	var candidate auditDocument
	if err != nil || len(data) == 0 || len(data) > maxAuditBytes || json.Unmarshal(data, &candidate) != nil {
		return errors.New("audit journal cannot be loaded")
	}
	if err := candidate.validate(j.evidence, j.session); err != nil {
		return err
	}
	j.document = candidate
	return nil
}

func (j *auditJournal) lastSequenceLocked() uint64 {
	if len(j.document.Segments) == 0 {
		return 0
	}
	return j.document.Segments[len(j.document.Segments)-1].LastSequence
}

func (j *auditJournal) updateSession(session providersession.SessionRef) {
	j.mu.Lock()
	j.session = session
	j.mu.Unlock()
}

// recoverCursor binds a fresh supervisor to retained audit evidence before it
// may emit a recovered event. Missing, corrupt, or cursor-mismatched evidence
// is deliberately rejected rather than making prior work appear to survive.
func (j *auditJournal) recoverCursor(ctx context.Context, evidence string, session providersession.SessionRef, cursor uint64, incarnation ...providersession.Correlation) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.document.Version != 0 || !safeEvidence(evidence) {
		return errors.New("audit recovery evidence is ambiguous")
	}
	var candidate auditDocument
	data, err := j.store.Load(ctx, evidence)
	if err != nil || len(data) == 0 || len(data) > maxAuditBytes || json.Unmarshal(data, &candidate) != nil {
		return errors.New("audit recovery evidence is missing")
	}
	if err := candidate.validate(evidence, session); err != nil || candidate.LastEvent != cursor {
		return errors.New("audit recovery cursor is invalid")
	}
	if err := candidate.validatePersistenceCompleted(session, cursor); err != nil {
		return err
	}
	if err := candidate.validateRecoveryIncarnation(session, cursor, incarnation); err != nil {
		return err
	}
	j.evidence, j.session, j.document = evidence, session, candidate
	return nil
}

// recoverCursorAfterIdleShutdown accepts either the exact idle cursor or one
// subsequent clean local shutdown event. Any other event suffix remains
// ambiguous and is rejected.
func (j *auditJournal) recoverCursorAfterIdleShutdown(ctx context.Context, evidence string, session providersession.SessionRef, cursor uint64, incarnation ...providersession.Correlation) (uint64, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.document.Version != 0 || !safeEvidence(evidence) {
		return 0, errors.New("audit recovery evidence is ambiguous")
	}
	var candidate auditDocument
	data, err := j.store.Load(ctx, evidence)
	if err != nil || len(data) == 0 || len(data) > maxAuditBytes || json.Unmarshal(data, &candidate) != nil {
		return 0, errors.New("audit recovery evidence is missing")
	}
	if err := candidate.validate(evidence, session); err != nil || candidate.LastEvent < cursor || candidate.LastEvent > cursor+1 {
		return 0, errors.New("audit recovery cursor is invalid")
	}
	if err := candidate.validatePersistenceCompleted(session, cursor); err != nil {
		return 0, err
	}
	if err := candidate.validateRecoveryIncarnation(session, cursor, incarnation); err != nil {
		return 0, err
	}
	if candidate.LastEvent == cursor {
		j.evidence, j.session, j.document = evidence, session, candidate
		return cursor, nil
	}
	var suffix *AuditRecord
	for segmentIndex := range candidate.Segments {
		for recordIndex := range candidate.Segments[segmentIndex].Records {
			record := &candidate.Segments[segmentIndex].Records[recordIndex]
			if record.EventSequence == cursor+1 {
				if suffix != nil {
					return 0, errors.New("audit recovery suffix is ambiguous")
				}
				suffix = record
			}
		}
	}
	if suffix == nil || suffix.Operation != "disconnect" || suffix.Outcome != "failed" || suffix.Lifecycle != "disconnected" || suffix.Summary != string(DisconnectShutdown) || suffix.Session != session || suffix.Correlation != (providersession.Correlation{}) {
		return 0, errors.New("audit recovery suffix is unsafe")
	}
	j.evidence, j.session, j.document = evidence, session, candidate
	return cursor + 1, nil
}

// validateRecoveryIncarnation binds the retained idle event to its snapshot owner.
func (d auditDocument) validateRecoveryIncarnation(session providersession.SessionRef, cursor uint64, incarnation []providersession.Correlation) error {
	if len(incarnation) == 0 {
		return nil
	}
	if len(incarnation) != 1 || !validID(incarnation[0].ProcessIncarnationID) || !validID(incarnation[0].ConnectionID) {
		return errors.New("audit recovery incarnation is invalid")
	}
	for _, segment := range d.Segments {
		for _, record := range segment.Records {
			if record.EventSequence != cursor {
				continue
			}
			if record.Session != session || record.Summary != "thread_idle" || record.Correlation.ProcessIncarnationID != incarnation[0].ProcessIncarnationID || record.Correlation.ConnectionID != incarnation[0].ConnectionID {
				return errors.New("audit recovery incarnation does not match snapshot")
			}
			return nil
		}
	}
	return errors.New("audit recovery idle evidence is missing")
}

func (d auditDocument) validatePersistenceCompleted(session providersession.SessionRef, cursor uint64) error {
	foundIdle := false
	for _, segment := range d.Segments {
		for _, record := range segment.Records {
			if record.EventSequence == cursor {
				foundIdle = record.Session == session && record.Summary == "thread_idle"
				continue
			}
			if !foundIdle {
				continue
			}
			if record.EventSequence != 0 {
				return errors.New("audit evidence lacks completed idle persistence")
			}
			if record.Operation == "persistence" && record.Outcome == "completed" && record.Lifecycle == "idle" && record.Summary == "thread_idle" && record.Session == session {
				return nil
			}
		}
	}
	return errors.New("audit evidence lacks completed idle persistence")
}

// MakeStoreDirectory durably installs any missing directory entries before writes.
func MakeStoreDirectory(directory string) error {
	return makeStoreDirectory(directory, SyncDirectory)
}

// Failed creation attempts retain only the sync obligations they introduced.
// The bounded process-local tracker does not make pre-existing unrelated
// ancestors part of a store's durability or access contract.
var pendingDirectorySyncs = struct {
	sync.Mutex
	paths map[string][]string
}{paths: map[string][]string{}}

const maxPendingDirectorySyncs = 64

func makeStoreDirectory(directory string, syncDirectory func(string) error) error {
	root, err := filepath.Abs(directory)
	if err != nil {
		return err
	}
	var createdEntries []string
	current := root
	for {
		if _, err := os.Stat(current); err == nil {
			break
		} else if !errors.Is(err, os.ErrNotExist) {
			return err
		}
		createdEntries = append(createdEntries, current)
		parent := filepath.Dir(current)
		if parent == current {
			return errors.New("store directory has no existing ancestor")
		}
		current = parent
	}
	if len(createdEntries) != 0 {
		// This existing directory receives the highest new directory entry.
		createdEntries = append(createdEntries, current)
	}
	pendingDirectorySyncs.Lock()
	paths := append([]string(nil), pendingDirectorySyncs.paths[root]...)
	for _, path := range createdEntries {
		if !slices.Contains(paths, path) {
			paths = append(paths, path)
		}
	}
	if len(paths) != 0 {
		if _, tracked := pendingDirectorySyncs.paths[root]; !tracked && len(pendingDirectorySyncs.paths) >= maxPendingDirectorySyncs {
			pendingDirectorySyncs.Unlock()
			return errors.New("too many unresolved directory sync attempts")
		}
		pendingDirectorySyncs.paths[root] = paths
	}
	pendingDirectorySyncs.Unlock()
	if err := os.MkdirAll(directory, 0o700); err != nil {
		return err
	}
	for _, path := range paths {
		if err := syncDirectory(path); err != nil {
			return err
		}
	}
	pendingDirectorySyncs.Lock()
	delete(pendingDirectorySyncs.paths, root)
	pendingDirectorySyncs.Unlock()
	return nil
}

// SyncDirectory commits package-owned directory entries where directory fsync is supported.
// Windows has no directory-fsync claim; native Windows durability needs separate proof.
func SyncDirectory(directory string) error {
	if runtime.GOOS == "windows" {
		return nil
	}
	file, err := os.Open(directory)
	if err != nil {
		return err
	}
	syncErr := file.Sync()
	closeErr := file.Close()
	if syncErr != nil {
		return syncErr
	}
	return closeErr
}

func (r AuditRecord) validContent(provider string, requireUnsetSequence bool) error {
	if r.Version != auditSchemaVersion {
		return errors.New("audit record version is invalid")
	}
	if !validAuditOperation(r.Operation) {
		return errors.New("audit operation is invalid")
	}
	if !validAuditOutcome(r.Outcome) {
		return errors.New("audit outcome is invalid")
	}
	if !validAuditLifecycle(r.Lifecycle) {
		return errors.New("audit lifecycle is invalid")
	}
	if !validAuditSummary(r.Summary) {
		return fmt.Errorf("audit summary is invalid: %q", r.Summary)
	}
	if !validAuditBucket(r.Progress) || !validAuditBucket(r.Latency) {
		return errors.New("audit bucket is invalid")
	}
	if validateSupervisorSession(r.Session) != nil || r.Session.Provider != provider {
		return errors.New("audit session is invalid")
	}
	if !validAuditCorrelation(r.Correlation, r.Session.SessionID) {
		return errors.New("audit correlation is invalid")
	}
	if requireUnsetSequence && r.Sequence != 0 {
		return errors.New("audit sequence is not new")
	}
	return nil
}

func (d auditDocument) validate(evidence string, session providersession.SessionRef) error {
	if d.Version != auditSchemaVersion || !safeEvidence(d.Evidence) || d.Evidence != evidence || validateSupervisorSession(d.Session) != nil || d.Session.Provider != session.Provider || d.PriorEvent > d.LastEvent || len(d.Segments) > maxAuditSegments {
		return errors.New("audit document is invalid")
	}
	var lastSequence uint64
	lastEvent := d.PriorEvent
	for index, segment := range d.Segments {
		if len(segment.Records) == 0 || len(segment.Records) > maxAuditRecords || segment.FirstSequence == 0 || segment.LastSequence < segment.FirstSequence {
			return errors.New("audit segment is invalid")
		}
		if index == 0 {
			lastSequence = segment.FirstSequence - 1
		} else if segment.FirstSequence != lastSequence+1 {
			return errors.New("audit sequence has a gap")
		}
		for _, record := range segment.Records {
			if record.Sequence != lastSequence+1 || record.validContent(session.Provider, false) != nil {
				return errors.New("audit record ordering is invalid")
			}
			lastSequence = record.Sequence
			if record.EventSequence != 0 {
				if record.EventSequence != lastEvent+1 {
					return errors.New("audit event sequence has a gap")
				}
				lastEvent = record.EventSequence
			}
		}
		if segment.LastSequence != lastSequence {
			return errors.New("audit segment cursor is invalid")
		}
	}
	if lastEvent != d.LastEvent {
		return errors.New("audit event cursor is invalid")
	}
	return nil
}

func validAuditOperation(value string) bool {
	switch value {
	case "initialization", "lifecycle", "approval", "user_input", "cancellation", "recovery", "persistence", "disconnect", "shutdown", "event":
		return true
	default:
		return false
	}
}
func validAuditOutcome(value string) bool {
	switch value {
	case "accepted", "completed", "rejected", "expired", "failed", "delivered", "resolved":
		return true
	}
	return false
}
func validAuditLifecycle(value string) bool {
	switch value {
	case "ready", "running", "waiting", "terminal", "disconnected", "idle":
		return true
	}
	return false
}
func validAuditSummary(value string) bool {
	if value == "" {
		return true
	}
	if strings.HasPrefix(value, "token_usage_total_") {
		return len(value) <= 30 && strings.Trim(value[len("token_usage_total_"):], "0123456789") == ""
	}
	for _, prefix := range []string{"thread_", "turn_", "item_", "warning_", "error_", "recovery_", "snapshot_"} {
		if strings.HasPrefix(value, prefix) {
			return safeAuditClass(value)
		}
	}
	switch value {
	case "initialized", "approval_requested", "user_input_requested", "approval_resolved", "user_input_delivered", "user_input_resolved", "cancellation_requested", "background_process_risk_possible", "cancelled", "recovered_idle", "thread_checked", "approval_delivered", "request_expired", "interrupt_delivered", "audit_rejected":
		return true
	default:
		return validAuditDisconnectReason(value)
	}
}

func safeAuditClass(value string) bool {
	if len(value) == 0 || len(value) > 64 {
		return false
	}
	for _, character := range value {
		if !(character >= 'a' && character <= 'z' || character >= '0' && character <= '9' || character == '_') {
			return false
		}
	}
	return true
}

func validAuditDisconnectReason(value string) bool {
	switch DisconnectReason(value) {
	case DisconnectAccountNotice, DisconnectThreadClosed, DisconnectThreadDeleted, DisconnectNativeDelegation:
		return true
	case DisconnectStartupFailure, DisconnectStartupDeadline, DisconnectChildExit, DisconnectTransportClosed, DisconnectMalformedInput, DisconnectLivenessDeadline, DisconnectShutdown, DisconnectRequestDeadline, DisconnectMalformedEnvelope, DisconnectCorrelationMismatch, DisconnectProviderError, DisconnectInitializationRejected, DisconnectUnsupportedSchema, DisconnectUnsupportedCapability, DisconnectModelRerouted, DisconnectPolicyMismatch, DisconnectLifecycleRejected, DisconnectUnsupportedLifecycle, DisconnectUnsupportedEvent, DisconnectEventOrdering, DisconnectDecisionRejected, DisconnectApprovalDenied, DisconnectCancellationRejected, DisconnectPersistenceFailure, DisconnectAuditFailure, DisconnectUnsafeConfiguration, DisconnectTransportOwnership:
		return true
	default:
		return false
	}
}

func validAuditCorrelation(correlation providersession.Correlation, session string) bool {
	values := []string{correlation.ProcessIncarnationID, correlation.ConnectionID, correlation.SessionID, correlation.InteractionID, correlation.ActivityID, correlation.RequestID, correlation.DecisionID}
	for _, value := range values {
		if value != "" && !validID(value) {
			return false
		}
	}
	return correlation.SessionID == "" || correlation.SessionID == session
}
func validAuditBucket(value string) bool {
	switch value {
	case "", "none", "low", "medium", "high", "very_high":
		return true
	}
	return false
}
func safeEvidence(value string) bool {
	request := providersession.RecoveryRequest{Session: providersession.SessionRef{Provider: "audit", SessionID: "audit"}, RecoveryEvidence: value}
	return len(value) > 0 && len(value) <= 128 && request.Validate() == nil
}

func auditLatency(start time.Time) string {
	if start.IsZero() {
		return "none"
	}
	switch elapsed := time.Since(start); {
	case elapsed < 10*time.Millisecond:
		return "low"
	case elapsed < 100*time.Millisecond:
		return "medium"
	case elapsed < time.Second:
		return "high"
	default:
		return "very_high"
	}
}

func auditProgress(sequence uint64) string {
	switch {
	case sequence < 10:
		return "low"
	case sequence < 100:
		return "medium"
	case sequence < 1000:
		return "high"
	default:
		return "very_high"
	}
}
