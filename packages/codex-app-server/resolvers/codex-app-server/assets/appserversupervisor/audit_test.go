package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

type failingAuditStore struct {
	memoryAuditStore
	err error
}

func (s *failingAuditStore) Save(ctx context.Context, evidence string, data []byte) error {
	if s.err != nil {
		return s.err
	}
	return s.memoryAuditStore.Save(ctx, evidence, data)
}

func auditTestRecord(session providersession.SessionRef, event uint64) AuditRecord {
	return AuditRecord{Version: auditSchemaVersion, EventSequence: event, Operation: "event", Outcome: "completed", Lifecycle: "ready", Summary: "initialized", Session: session, Progress: "low", Latency: "none"}
}

func TestAuditJournalIsBoundedContiguousAndRedacted(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	store := &memoryAuditStore{}
	journal := newAuditJournal(session, "audit-safe", store)
	for sequence := uint64(1); sequence <= maxAuditRecords+2; sequence++ {
		if err := journal.append(context.Background(), auditTestRecord(session, sequence)); err != nil {
			t.Fatal(err)
		}
	}
	data, err := store.Load(context.Background(), "audit-safe")
	if err != nil || len(data) > maxAuditBytes {
		t.Fatalf("audit document = %d, %v", len(data), err)
	}
	var document auditDocument
	if json.Unmarshal(data, &document) != nil || document.LastEvent != maxAuditRecords+2 || len(document.Segments) != 2 {
		t.Fatalf("document = %+v", document)
	}
	for _, forbidden := range []string{"jsonrpc", "prompt", "command", "patch", "path", "credential", "token text", "provider error", "process detail"} {
		if strings.Contains(strings.ToLower(string(data)), forbidden) {
			t.Fatalf("audit leaked %q: %s", forbidden, data)
		}
	}
}

func TestAuditJournalRejectsDuplicateGapCrossSessionAndCorruptEvidence(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	store := &memoryAuditStore{}
	journal := newAuditJournal(session, "audit-safe", store)
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err != nil {
		t.Fatal(err)
	}
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err == nil {
		t.Fatal("duplicate event evidence was accepted")
	}
	if err := journal.append(context.Background(), auditTestRecord(session, 3)); err == nil {
		t.Fatal("gapped event evidence was accepted")
	}
	cross := auditTestRecord(providersession.SessionRef{Provider: "test", SessionID: "other"}, 2)
	if err := journal.append(context.Background(), cross); err == nil {
		t.Fatal("cross-session evidence was accepted")
	}
	store.data["audit-safe"] = []byte(`{"version":1`)
	other := newAuditJournal(session, "audit-safe", store)
	if err := other.append(context.Background(), auditTestRecord(session, 2)); err == nil {
		t.Fatal("partial evidence was accepted")
	}
}

func TestAuditStoreRejectsOversizedAndWriteFailure(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	store := &failingAuditStore{err: errors.New("write failed")}
	journal := newAuditJournal(session, "audit-safe", store)
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err == nil {
		t.Fatal("write failure was accepted")
	}
	file := FileAuditStore{Root: t.TempDir()}
	if err := file.Save(context.Background(), "audit-safe", []byte(strings.Repeat("x", maxAuditBytes+1))); err == nil {
		t.Fatal("oversized document was accepted")
	}
	if _, err := file.Load(context.Background(), "audit-safe"); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("interrupted write left evidence: %v", err)
	}
}

func TestAuditProjectionRejectsUnsafeClassesAndFailsClosed(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	journal := newAuditJournal(session, "audit-safe", &memoryAuditStore{})
	unsafe := auditTestRecord(session, 1)
	unsafe.Summary = "private_prompt"
	if err := journal.append(context.Background(), unsafe); err == nil {
		t.Fatal("unsafe summary was accepted")
	}
	cross := auditTestRecord(session, 1)
	cross.Correlation.SessionID = "other"
	if err := journal.append(context.Background(), cross); err == nil {
		t.Fatal("cross-session correlation was accepted")
	}
	if auditLatency(time.Time{}) != "none" || auditProgress(1) != "low" || auditProgress(1000) != "very_high" {
		t.Fatal("safe timing or progress buckets changed")
	}

	child := newFakeChild()
	failing := &failingAuditStore{err: errors.New("write failed")}
	s, err := NewWithStores(session, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines(), testInitialization(), nil, failing)
	if err != nil {
		t.Fatal(err)
	}
	if err := startInitialized(t, s, child, ""); err == nil || s.State() != providersession.StateDisconnected {
		t.Fatalf("audit write failure did not fail closed: %v, %s", err, s.State())
	}
	if event := nextEvent(t, s); event.Summary != string(DisconnectAuditFailure) {
		t.Fatalf("event = %+v", event)
	}
}

func TestAuditAcceptsBoundedCurrentErrorProjection(t *testing.T) {
	session := providersession.SessionRef{Provider: "codex", SessionID: "thread-1"}
	record := AuditRecord{Version: auditSchemaVersion, EventSequence: 1, Operation: "event", Outcome: "completed", Lifecycle: "running", Summary: "error_other", Session: session, Correlation: providersession.Correlation{ProcessIncarnationID: "process-1", ConnectionID: "connection-1", SessionID: session.SessionID, InteractionID: "turn-1"}, Progress: "low", Latency: "none"}
	if err := newAuditJournal(session, "audit-safe", &memoryAuditStore{}).append(context.Background(), record); err != nil {
		t.Fatalf("bounded current error projection was rejected: %v", err)
	}
}

func TestDefaultAuditStoresAreSupervisorLocal(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	first := newAuditJournal(session, "same-evidence", nil)
	second := newAuditJournal(session, "same-evidence", nil)
	if first.store == second.store {
		t.Fatal("default audit store is shared")
	}
	if err := first.append(context.Background(), auditTestRecord(session, 1)); err != nil {
		t.Fatal(err)
	}
	if _, err := second.store.Load(context.Background(), "same-evidence"); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("another supervisor retained default evidence: %v", err)
	}
}

func TestAuditSaveFailurePreservesDocumentAndAllowsExactRetry(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	store := &failingAuditStore{}
	journal := newAuditJournal(session, "retry-evidence", store)
	for sequence := uint64(1); sequence <= maxAuditRecords; sequence++ {
		if err := journal.append(context.Background(), auditTestRecord(session, sequence)); err != nil {
			t.Fatal(err)
		}
	}
	before, _ := json.Marshal(journal.document)
	store.err = errors.New("injected save failure")
	if err := journal.append(context.Background(), auditTestRecord(session, maxAuditRecords+1)); err == nil {
		t.Fatal("rejected save returned success")
	}
	after, _ := json.Marshal(journal.document)
	if string(before) != string(after) {
		t.Fatal("failed save changed retained slices or cursor")
	}
	store.err = nil
	if err := journal.append(context.Background(), auditTestRecord(session, maxAuditRecords+2)); err == nil {
		t.Fatal("later event skipped the rejected record")
	}
	if err := journal.append(context.Background(), auditTestRecord(session, maxAuditRecords+1)); err != nil {
		t.Fatalf("same event could not be retried: %v", err)
	}
}

func TestRejectedRecoveryJournalDoesNotAdoptEvidenceOrCursor(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "thread-1"}
	for _, afterShutdown := range []bool{false, true} {
		t.Run(fmt.Sprintf("shutdown-%t", afterShutdown), func(t *testing.T) {
			store := saveAuditCursor(t, "old-evidence", session, 7)
			journal := newAuditJournal(session, "fresh-evidence", store)
			incarnation := providersession.Correlation{ProcessIncarnationID: "wrong-process", ConnectionID: "connection-old"}
			var err error
			if afterShutdown {
				_, err = journal.recoverCursorAfterIdleShutdown(context.Background(), "old-evidence", session, 7, incarnation)
			} else {
				err = journal.recoverCursor(context.Background(), "old-evidence", session, 7, incarnation)
			}
			if err == nil {
				t.Fatal("mismatched incarnation was accepted")
			}
			if journal.evidence != "fresh-evidence" || journal.document.Version != 0 {
				t.Fatal("rejected evidence was adopted")
			}
			if err := journal.append(context.Background(), auditTestRecord(session, 1)); err != nil {
				t.Fatalf("fresh journal was poisoned: %v", err)
			}
		})
	}
}

func TestFileAuditStoreCreatesNestedDurableRoot(t *testing.T) {
	root := filepath.Join(t.TempDir(), "one", "two")
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	store := FileAuditStore{Root: root}
	journal := newAuditJournal(session, "nested-evidence", store)
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Load(context.Background(), "nested-evidence"); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		if err := SyncDirectory(filepath.Join(root, "absent")); err == nil {
			t.Fatal("directory sync failure was hidden")
		}
	}
}

func TestAuditRetentionPreservesIdleAcrossPersistenceByteRotation(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "thread-1"}
	store := &memoryAuditStore{}
	journal := newAuditJournal(session, "retained-idle", store)
	correlation := providersession.Correlation{
		ProcessIncarnationID: strings.Repeat("p", 90), ConnectionID: strings.Repeat("c", 90),
		SessionID: session.SessionID, InteractionID: strings.Repeat("t", 90),
	}
	sequence := uint64(0)
	for sequence < 100 {
		sequence++
		record := auditTestRecord(session, sequence)
		record.Correlation = correlation
		if err := journal.append(context.Background(), record); err != nil {
			t.Fatal(err)
		}
		data, err := store.Load(context.Background(), "retained-idle")
		if err != nil {
			t.Fatal(err)
		}
		if len(data) > maxAuditBytes-700 {
			break
		}
	}
	idleCursor := sequence + 1
	idle := auditTestRecord(session, idleCursor)
	idle.Summary, idle.Lifecycle, idle.Correlation = "thread_idle", "idle", correlation
	if err := journal.append(context.Background(), idle); err != nil {
		t.Fatal(err)
	}
	before, _ := store.Load(context.Background(), "retained-idle")
	attempted := AuditRecord{Version: auditSchemaVersion, Operation: "persistence", Outcome: "accepted", Lifecycle: "idle", Summary: "thread_idle", Session: session, Progress: "low", Latency: "none"}
	completion := attempted
	completion.Outcome = "completed"
	attemptBytes, _ := json.Marshal(attempted)
	completionBytes, _ := json.Marshal(completion)
	if len(before)+len(attemptBytes)+len(completionBytes) <= maxAuditBytes {
		t.Fatal("fixture did not cross the byte budget during persistence")
	}
	for _, record := range []AuditRecord{attempted, completion} {
		if err := journal.append(context.Background(), record); err != nil {
			t.Fatal(err)
		}
	}
	shutdown := auditTestRecord(session, idleCursor+1)
	shutdown.Operation, shutdown.Outcome, shutdown.Lifecycle, shutdown.Summary = "disconnect", "failed", "disconnected", string(DisconnectShutdown)
	if err := journal.append(context.Background(), shutdown); err != nil {
		t.Fatal(err)
	}
	recovered := newAuditJournal(session, "fresh-evidence", store)
	cursor, err := recovered.recoverCursorAfterIdleShutdown(context.Background(), "retained-idle", session, idleCursor, correlation)
	if err != nil || cursor != idleCursor+1 {
		t.Fatalf("idle evidence or shutdown suffix retired: cursor=%d err=%v", cursor, err)
	}
	data, _ := store.Load(context.Background(), "retained-idle")
	if len(data) > maxAuditBytes {
		t.Fatal("protected idle evidence exceeded retention bound")
	}
}

type syncFailingAuditStore struct {
	FileAuditStore
	syncErr error
}

func (s *syncFailingAuditStore) Save(ctx context.Context, evidence string, data []byte) error {
	return s.FileAuditStore.save(ctx, evidence, data, func(directory string) error {
		if s.syncErr != nil {
			return s.syncErr
		}
		return SyncDirectory(directory)
	})
}

func TestInstalledAuditDurabilityFailureReconcilesJournalBeforeNextAppend(t *testing.T) {
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	syncErr := errors.New("directory sync failed after rename")
	store := &syncFailingAuditStore{FileAuditStore: FileAuditStore{Root: t.TempDir()}, syncErr: syncErr}
	journal := newAuditJournal(session, "installed-evidence", store)
	err := journal.append(context.Background(), auditTestRecord(session, 1))
	var installed *AuditInstallError
	if !errors.As(err, &installed) || !errors.Is(err, syncErr) {
		t.Fatalf("post-install error lost its classification: %v", err)
	}
	data, err := store.Load(context.Background(), "installed-evidence")
	if err != nil {
		t.Fatal(err)
	}
	var document auditDocument
	if json.Unmarshal(data, &document) != nil || document.LastEvent != 1 || journal.document.LastEvent != 1 {
		t.Fatal("installed document and retained cursor disagree")
	}
	store.syncErr = nil
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err == nil {
		t.Fatal("already installed event was retried as a new append")
	}
	if err := journal.append(context.Background(), auditTestRecord(session, 2)); err != nil {
		t.Fatalf("later append could not extend installed evidence: %v", err)
	}
}

func TestAuditAcceptsFullLengthNativeCorrelationIdentifiers(t *testing.T) {
	session := providersession.SessionRef{Provider: strings.Repeat("p", 128), SessionID: strings.Repeat("s", 128)}
	record := auditTestRecord(session, 1)
	record.Correlation = providersession.Correlation{
		ProcessIncarnationID: strings.Repeat("p", 128), ConnectionID: strings.Repeat("c", 128),
		SessionID: session.SessionID, InteractionID: strings.Repeat("t", 128),
		ActivityID: strings.Repeat("a", 128), RequestID: strings.Repeat("r", 128), DecisionID: strings.Repeat("d", 128),
	}
	data, err := json.Marshal(record)
	if err != nil || len(data) <= 1024 || len(data) > maxAuditRecordBytes {
		t.Fatalf("full correlation fixture size = %d, err=%v", len(data), err)
	}
	journal := newAuditJournal(session, "long-correlation", &memoryAuditStore{})
	if err := journal.append(context.Background(), record); err != nil {
		t.Fatalf("accepted native identifiers exceed audit bound: %v", err)
	}
}

func TestStoreDirectoryRetryRecommitsExistingAncestorEntries(t *testing.T) {
	root := t.TempDir()
	target := filepath.Join(root, "one", "two")
	failedParent := filepath.Join(root, "one")
	expected := errors.New("parent sync failed")
	fail := true
	seen := map[string]int{}
	syncDirectory := func(directory string) error {
		seen[directory]++
		if directory == failedParent && fail {
			return expected
		}
		return nil
	}
	for attempt := 0; attempt < 2; attempt++ {
		if err := makeStoreDirectory(target, syncDirectory); !errors.Is(err, expected) {
			t.Fatalf("retry %d hid the failed ancestor sync: %v", attempt, err)
		}
	}
	if seen[failedParent] != 2 {
		t.Fatal("existing directory skipped pending ancestor durability")
	}
	fail = false
	if err := makeStoreDirectory(target, syncDirectory); err != nil {
		t.Fatal(err)
	}
}

func TestExistingStoreDoesNotRequireReadAccessToUnrelatedAncestors(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX directory search permissions")
	}
	opaque := filepath.Join(t.TempDir(), "opaque")
	root := filepath.Join(opaque, "private", "existing-store")
	if err := os.MkdirAll(root, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(opaque, 0o111); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(opaque, 0o700) })
	if err := MakeStoreDirectory(root); err != nil {
		t.Fatalf("existing store inspected unrelated ancestor: %v", err)
	}
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	journal := newAuditJournal(session, "private-evidence", FileAuditStore{Root: root})
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err != nil {
		t.Fatalf("private existing store required ancestor read permission: %v", err)
	}
}

func TestExistingStoreDoesNotSyncUnrelatedAncestorEntries(t *testing.T) {
	root := t.TempDir()
	calls := 0
	if err := makeStoreDirectory(root, func(string) error {
		calls++
		return errors.New("unrelated existing entry must not be synced")
	}); err != nil {
		t.Fatal(err)
	}
	if calls != 0 {
		t.Fatal("existing directory introduced an ancestor sync obligation")
	}
}

func TestAuditSaveIgnoresInterruptedTemporaryFile(t *testing.T) {
	store := FileAuditStore{Root: t.TempDir()}
	evidence := "orphaned-temporary-file"
	path, err := store.path(evidence)
	if err != nil {
		t.Fatal(err)
	}
	orphan := []byte("interrupted prior process")
	if err := os.WriteFile(path+".tmp-1", orphan, 0o600); err != nil {
		t.Fatal(err)
	}
	session := providersession.SessionRef{Provider: "test", SessionID: "session"}
	journal := newAuditJournal(session, evidence, store)
	if err := journal.append(context.Background(), auditTestRecord(session, 1)); err != nil {
		t.Fatalf("orphaned temporary file blocked new save: %v", err)
	}
	if _, err := store.Load(context.Background(), evidence); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(path + ".tmp-1")
	if err != nil || string(data) != string(orphan) {
		t.Fatalf("new save overwrote orphaned file: %q, %v", data, err)
	}
}
