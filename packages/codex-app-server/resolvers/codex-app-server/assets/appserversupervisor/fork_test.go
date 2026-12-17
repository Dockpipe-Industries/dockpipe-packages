package appserversupervisor

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/providersession"
)

type forkFixture struct {
	supervisor *Supervisor
	child      *fakeChild
	scanner    *bufio.Scanner
	policy     LifecyclePolicy
	parent     providersession.RecoveryRequest
	snapshots  *memorySnapshotStore
	audits     *memoryAuditStore
}

type forkResult struct {
	reference LifecycleReference
	err       error
}

func newForkFixture(t *testing.T, cleanParentShutdown bool) forkFixture {
	t.Helper()
	return newChildFixture(t, cleanParentShutdown, false)
}

func newChildFixture(t *testing.T, cleanParentShutdown, review bool) forkFixture {
	t.Helper()
	parent := providersession.RecoveryRequest{
		Session: providersession.SessionRef{Provider: "test", SessionID: "parent-thread"}, RecoveryEvidence: "parent-evidence",
	}
	snapshots := &memorySnapshotStore{}
	audits := saveAuditCursor(t, parent.RecoveryEvidence, parent.Session, 7)
	if cleanParentShutdown {
		journal := newAuditJournal(parent.Session, parent.RecoveryEvidence, audits)
		if err := journal.recoverCursor(context.Background(), parent.RecoveryEvidence, parent.Session, 7); err != nil {
			t.Fatal(err)
		}
		shutdown := AuditRecord{
			Version: auditSchemaVersion, EventSequence: 8, Operation: "disconnect", Outcome: "failed", Lifecycle: "disconnected",
			Summary: string(DisconnectShutdown), Session: parent.Session, Progress: "low", Latency: "none",
		}
		if err := journal.append(context.Background(), shutdown); err != nil {
			t.Fatal(err)
		}
	}

	child := newFakeChild()
	initialization := testInitialization()
	initialization.StableWire = true
	initialization.Review = review
	launcher := fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}
	s, err := NewWithStoresAndIdentity(
		providersession.SessionRef{Provider: "test", SessionID: "provisional-child"}, launcher, testDeadlines(), initialization,
		snapshots, audits, DurableIdentity{RecoveryEvidence: "child-evidence", ProcessIncarnationID: "process-new", ConnectionID: "connection-new"},
	)
	if err != nil {
		t.Fatal(err)
	}
	cleanupLifecycleFixture(t, s, child)
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	scanner := bufio.NewScanner(child.stdinR)
	var policy LifecyclePolicy
	if review {
		policy = selectReviewPolicyForTest(t, s, scanner, child)
	} else {
		policy = selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	}
	saveRecoverySnapshot(t, snapshots, validRecoverySnapshot(policy, parent.Session, parent.RecoveryEvidence))
	return forkFixture{s, child, scanner, policy, parent, snapshots, audits}
}

func (f forkFixture) begin() <-chan forkResult {
	completed := make(chan forkResult, 1)
	go func() {
		reference, err := f.supervisor.ForkThread(context.Background(), f.policy, f.parent)
		completed <- forkResult{reference, err}
	}()
	return completed
}

func writeForkReply(t *testing.T, child *fakeChild, id uint64, result map[string]any) {
	t.Helper()
	frame := struct {
		ID     uint64         `json:"id"`
		Result map[string]any `json:"result"`
	}{id, result}
	encoder := json.NewEncoder(child.stdoutW)
	if err := encoder.Encode(frame); err != nil {
		t.Fatal(err)
	}
}

func forkFixtureList(workspace, id string, cursor *string) map[string]any {
	rows := []map[string]any{}
	if id != "" {
		rows = append(rows, map[string]any{"id": id, "cwd": workspace, "updatedAt": 123})
	}
	return map[string]any{"data": rows, "nextCursor": cursor}
}

func forkFixtureRead(workspace, id, status string) map[string]any {
	return map[string]any{"thread": map[string]any{
		"id": id, "cwd": workspace, "turns": []any{}, "status": map[string]any{"type": status},
	}}
}

func forkFixtureReply(policy LifecyclePolicy, parent, child string) map[string]any {
	return map[string]any{
		"thread": map[string]any{
			"id": child, "cwd": policy.Workspace, "forkedFromId": parent, "ephemeral": false,
			"status": map[string]any{"type": "idle"}, "turns": []any{},
		},
		"cwd": policy.Workspace, "approvalPolicy": policy.ApprovalPolicy, "approvalsReviewer": policy.Reviewer,
		"model": policy.Model, "modelProvider": policy.ModelProvider, "reasoningEffort": policy.ReasoningEffort,
		"sandbox": map[string]any{
			"type": "workspaceWrite", "writableRoots": policy.WritableRoots, "networkAccess": false,
			"excludeSlashTmp": true, "excludeTmpdirEnvVar": true,
		},
	}
}

func TestForkAdoptsChildAndPersistsSeparateIdleContinuation(t *testing.T) {
	f := newForkFixture(t, true)
	ctx := context.Background()
	parentID := f.parent.Session.SessionID
	priorSnapshot, err := f.snapshots.Load(ctx, f.parent.RecoveryEvidence)
	if err != nil {
		t.Fatal(err)
	}
	priorAudit, err := f.audits.Load(ctx, f.parent.RecoveryEvidence)
	if err != nil {
		t.Fatal(err)
	}
	result := f.begin()
	first := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 2))
	if first["archived"] != false || first["cwd"] != f.policy.Workspace || first["useStateDbOnly"] != true {
		t.Fatalf("parent inventory request not scoped: %#v", first)
	}
	cursor := "older-parent-page"
	writeForkReply(t, f.child, 2, forkFixtureList(f.policy.Workspace, "other-thread", &cursor))
	second := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 3))
	if second["cursor"] != cursor || second["archived"] != false || second["cwd"] != f.policy.Workspace {
		t.Fatalf("parent inventory continuation not scoped: %#v", second)
	}
	writeForkReply(t, f.child, 3, forkFixtureList(f.policy.Workspace, parentID, nil))
	read := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 4))
	if len(read) != 2 || read["threadId"] != parentID || read["includeTurns"] != false {
		t.Fatalf("parent reconciliation read unexpected metadata: %#v", read)
	}
	writeForkReply(t, f.child, 4, forkFixtureRead(f.policy.Workspace, parentID, "notLoaded"))

	fork := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/fork", 5))
	config, ok := fork["config"].(map[string]any)
	if !ok || config["model_reasoning_effort"] != f.policy.ReasoningEffort ||
		fork["threadId"] != parentID || fork["ephemeral"] != false || fork["cwd"] != f.policy.Workspace ||
		fork["model"] != f.policy.Model || fork["modelProvider"] != f.policy.ModelProvider ||
		fork["approvalPolicy"] != f.policy.ApprovalPolicy || fork["approvalsReviewer"] != f.policy.Reviewer ||
		fork["sandbox"] != f.policy.Sandbox || fork["path"] != nil || fork["lastTurnId"] != nil {
		t.Fatalf("native fork did not pin the exact parent and child policy: %#v", fork)
	}
	childID := "forked-child-thread"
	reply := forkFixtureReply(f.policy, parentID, childID)
	// A real fork can copy a rollout beyond the ordinary frame limit. Only
	// the exact outstanding stable fork reply receives the history budget.
	childMetadata := reply["thread"].(map[string]any)
	childMetadata["turns"] = []map[string]string{
		{"id": "copied", "private": strings.Repeat("s", maxFrameBytes+8)},
		{"id": "cancelled", "status": "interrupted"},
	}
	writeForkReply(t, f.child, 5, reply)
	outcome := awaitRecoveryResult(t, f.child, result)
	if outcome.err != nil || outcome.reference.Session.SessionID != childID || outcome.reference.Correlation.ProcessIncarnationID != "process-new" {
		t.Fatalf("fork did not establish its own reference: %+v", outcome)
	}

	turnStarted := make(chan forkResult, 1)
	go func() {
		reference, err := f.supervisor.StartPromptTurn(ctx, outcome.reference, f.policy, "ordinary child prompt")
		turnStarted <- forkResult{reference, err}
	}()
	turnRequest := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, turnStarted, "turn/start", 6))
	if turnRequest["threadId"] != childID || turnRequest["effort"] != f.policy.ReasoningEffort {
		t.Fatalf("a follow-up prompt did not use the forked child: %#v", turnRequest)
	}
	sendNotification(t, f.child, "thread/tokenUsage/updated", `{"threadId":"forked-child-thread","turnId":"copied","tokenUsage":{"totalTokens":12}}`)
	writeForkReply(t, f.child, 6, map[string]any{"turn": map[string]any{"id": "child-turn", "status": "inProgress"}})
	if outcome := awaitRecoveryResult(t, f.child, turnStarted); outcome.err != nil {
		t.Fatal(outcome.err)
	}
	_ = nextEvent(t, f.supervisor)
	requireReviewSummary(t, f.supervisor, "turn_started")
	sendNotification(t, f.child, "thread/status/changed", `{"threadId":"forked-child-thread","status":{"type":"active"}}`)
	requireReviewSummary(t, f.supervisor, "thread_active")
	sendNotification(t, f.child, "item/started", `{"threadId":"forked-child-thread","turnId":"child-turn","item":{"id":"answer","type":"agentMessage"}}`)
	requireReviewSummary(t, f.supervisor, "item_started")
	sendNotification(t, f.child, "item/completed", `{"threadId":"forked-child-thread","turnId":"child-turn","item":{"id":"answer","type":"agentMessage","text":"child result"}}`)
	requireReviewSummary(t, f.supervisor, "item_completed")
	sendNotification(t, f.child, "turn/completed", `{"threadId":"forked-child-thread","turn":{"id":"child-turn","status":"completed"}}`)
	requireReviewSummary(t, f.supervisor, "turn_completed")
	sendNotification(t, f.child, "thread/status/changed", `{"threadId":"forked-child-thread","status":{"type":"idle"}}`)
	requireReviewSummary(t, f.supervisor, "thread_idle")

	childEvidence := f.supervisor.RecoveryEvidence()
	childSnapshot, err := f.snapshots.Load(ctx, childEvidence)
	if err != nil || childEvidence == f.parent.RecoveryEvidence {
		t.Fatalf("child did not persist distinct idle evidence: %q, %v", childEvidence, err)
	}
	snapshot, err := parseSnapshot(childSnapshot, childEvidence)
	if err != nil || snapshot.Session.SessionID != childID || !snapshot.PersistenceConfirmed {
		t.Fatalf("wrong child snapshot: %+v, %v", snapshot, err)
	}
	afterSnapshot, _ := f.snapshots.Load(ctx, f.parent.RecoveryEvidence)
	afterAudit, _ := f.audits.Load(ctx, f.parent.RecoveryEvidence)
	if !bytes.Equal(priorSnapshot, afterSnapshot) || !bytes.Equal(priorAudit, afterAudit) {
		t.Fatal("native fork changed the parent evidence")
	}
}

func TestForkRejectsMissingCleanParentShutdownBeforeNativeCalls(t *testing.T) {
	f := newForkFixture(t, false)
	client := requireLifecycleClient(t, f.supervisor)
	result := awaitRecoveryResult(t, f.child, f.begin())
	if !errors.Is(result.err, ErrForkRejected) || result.reference != (LifecycleReference{}) || protocolRequestID(client) != 1 {
		t.Fatalf("an unconfirmed parent reached native fork setup: %+v", result)
	}
}

func TestForkRejectsUnscopedOrBusyParentBeforeMutation(t *testing.T) {
	for _, scenario := range []string{"not active", "wrong workspace", "busy"} {
		t.Run(scenario, func(t *testing.T) {
			f := newForkFixture(t, true)
			client := requireLifecycleClient(t, f.supervisor)
			parentID, workspace := f.parent.Session.SessionID, f.policy.Workspace
			result := f.begin()
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 2)
			wantRPC := uint64(2)
			if scenario == "not active" {
				writeForkReply(t, f.child, 2, forkFixtureList(workspace, "", nil))
			} else {
				writeForkReply(t, f.child, 2, forkFixtureList(workspace, parentID, nil))
				_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 3)
				wantRPC = 3
				status := "notLoaded"
				if scenario == "wrong workspace" {
					workspace = t.TempDir()
				}
				if scenario == "busy" {
					status = "active"
				}
				writeForkReply(t, f.child, 3, forkFixtureRead(workspace, parentID, status))
			}
			outcome := awaitRecoveryResult(t, f.child, result)
			if !errors.Is(outcome.err, ErrForkRejected) || outcome.reference != (LifecycleReference{}) || protocolRequestID(client) != wantRPC {
				t.Fatalf("an unsafe parent reached a mutating RPC: %+v", outcome)
			}
		})
	}
}

func TestForkClosesWithoutChildReferenceWhenMutationCannotBeVerified(t *testing.T) {
	for _, fixture := range []struct {
		name   string
		reason DisconnectReason
	}{
		{"transport closed", DisconnectTransportClosed},
		{"wrong policy", DisconnectPolicyMismatch},
		{"wrong lineage", DisconnectCorrelationMismatch},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			f := newForkFixture(t, true)
			client := requireLifecycleClient(t, f.supervisor)
			parentID := f.parent.Session.SessionID
			result := f.begin()
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 2)
			writeForkReply(t, f.child, 2, forkFixtureList(f.policy.Workspace, parentID, nil))
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 3)
			writeForkReply(t, f.child, 3, forkFixtureRead(f.policy.Workspace, parentID, "idle"))
			_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/fork", 4)
			switch fixture.name {
			case "transport closed":
				_ = f.child.stdoutW.Close()
			case "wrong policy":
				reply := forkFixtureReply(f.policy, parentID, "child-id")
				reply["approvalPolicy"] = "never"
				writeForkReply(t, f.child, 4, reply)
			case "wrong lineage":
				writeForkReply(t, f.child, 4, forkFixtureReply(f.policy, "other-parent", "child-id"))
			}
			outcome := awaitRecoveryResult(t, f.child, result)
			if !errors.Is(outcome.err, ErrForkRejected) || outcome.reference != (LifecycleReference{}) || protocolRequestID(client) != 4 {
				t.Fatalf("unconfirmed native fork returned a child or dispatched fallback: %+v", outcome)
			}
			requireDisconnected(t, f.supervisor, fixture.reason)
		})
	}
}

func TestForkReplyRequiresDistinctChildAndMatchingNativePolicy(t *testing.T) {
	policy := testLifecyclePolicy(t)
	const parentID = "parent-thread"
	const childID = "forked-child-thread"
	for _, fixture := range []struct {
		name string
		edit func(map[string]any, map[string]any)
		want DisconnectReason
	}{
		{"valid", func(_ map[string]any, _ map[string]any) {}, ""},
		{"same ID", func(_ map[string]any, child map[string]any) { child["id"] = parentID }, DisconnectCorrelationMismatch},
		{"wrong lineage", func(_ map[string]any, child map[string]any) { child["forkedFromId"] = "other-parent" }, DisconnectCorrelationMismatch},
		{"case alias", func(_ map[string]any, child map[string]any) { child["ForkedFromId"] = "other-parent" }, DisconnectCorrelationMismatch},
		{"ephemeral", func(_ map[string]any, child map[string]any) { child["ephemeral"] = true }, DisconnectUnsupportedLifecycle},
		{"busy", func(_ map[string]any, child map[string]any) { child["status"] = map[string]any{"type": "active"} }, DisconnectUnsupportedLifecycle},
		{"wrong model", func(reply map[string]any, _ map[string]any) { reply["model"] = "other-model" }, DisconnectPolicyMismatch},
		{"wrong reasoning", func(reply map[string]any, _ map[string]any) { reply["reasoningEffort"] = "low" }, DisconnectPolicyMismatch},
		{"wrong workspace", func(_ map[string]any, child map[string]any) { child["cwd"] = t.TempDir() }, DisconnectPolicyMismatch},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			reply := forkFixtureReply(policy, parentID, childID)
			fixture.edit(reply, reply["thread"].(map[string]any))
			payload, err := json.Marshal(reply)
			if err != nil {
				t.Fatal(err)
			}
			child, reason := projectForkThread(payload, policy, parentID)
			if reason != fixture.want || (reason == "" && child != childID) || (reason != "" && child != "") {
				t.Fatalf("unexpected fork projection: child=%q, reason=%q", child, reason)
			}
		})
	}
}
