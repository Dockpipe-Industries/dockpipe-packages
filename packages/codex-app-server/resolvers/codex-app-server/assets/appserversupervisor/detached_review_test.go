package appserversupervisor

import (
	"bytes"
	"context"
	"errors"
	"reflect"
	"sync/atomic"
	"testing"
)

func (fakeLauncher) pinnedDetachedReview(LifecyclePolicy) bool {
	return true
}

func beginDetachedReview(t *testing.T, f forkFixture, beforeWrite func() error, reviewModel string) <-chan forkResult {
	t.Helper()
	result := make(chan forkResult, 1)
	go func() {
		target := ReviewTarget{Type: "custom", Instructions: "Review changes"}
		ref, err := f.supervisor.StartDetachedReviewWithClaim(context.Background(), f.parent, f.policy, target, beforeWrite)
		result <- forkResult{ref, err}
	}()
	parent := f.parent.Session.SessionID
	_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/list", 4)
	writeForkReply(t, f.child, 4, forkFixtureList(f.policy.Workspace, parent, nil))
	_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/read", 5)
	writeForkReply(t, f.child, 5, forkFixtureRead(f.policy.Workspace, parent, "notLoaded"))
	_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "config/read", 6)
	features := make(map[string]bool)
	for _, feature := range readOnlyDisabledFeatures {
		features[feature] = false
	}
	config := map[string]any{
		"model": f.policy.Model, "model_provider": f.policy.ModelProvider, "review_model": reviewModel,
		"model_reasoning_effort": f.policy.ReasoningEffort, "approval_policy": "never",
		"sandbox_mode": "read-only", "web_search": "disabled", "features": features,
	}
	writeForkReply(t, f.child, 6, map[string]any{"config": config})
	return result
}

func resumeReviewParent(t *testing.T, f forkFixture, result <-chan forkResult) {
	t.Helper()
	parent := f.parent.Session.SessionID
	params := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "thread/resume", 7))
	if params["threadId"] != parent || params["sandbox"] != "read-only" || params["approvalPolicy"] != "never" {
		t.Fatalf("unexpected review parent resume: %+v", params)
	}
	sendNotification(t, f.child, "thread/status/changed", `{"threadId":"parent-thread","status":{"type":"idle"}}`)
	reply := forkFixtureReply(f.policy, "", parent)
	reply["sandbox"] = map[string]any{"type": "readOnly", "networkAccess": false}
	writeForkReply(t, f.child, 7, reply)
}

func TestDetachedReviewSeparatesParentAndChild(t *testing.T) {
	f := newChildFixture(t, true, true)
	ctx := context.Background()
	before, err := f.snapshots.Load(ctx, f.parent.RecoveryEvidence)
	if err != nil {
		t.Fatal(err)
	}
	audit, err := f.audits.Load(ctx, f.parent.RecoveryEvidence)
	if err != nil {
		t.Fatal(err)
	}
	var claims atomic.Int32
	result := beginDetachedReview(t, f, func() error {
		claims.Add(1)
		return nil
	}, f.policy.Model)
	resumeReviewParent(t, f, result)
	params := requestParams(t, awaitRecoveryRPC(t, f.child, f.scanner, result, "review/start", 8))
	if params["delivery"] != "detached" || params["threadId"] != "parent-thread" || claims.Load() != 1 {
		t.Fatalf("invalid detached request: %+v", params)
	}
	reviewItem(t, f.child, "started", "enter", reviewEnterItem, "Review changes")
	acknowledgeInterrupt(t, f.child, 8, reviewReply("thread-1"))
	outcome := awaitRecoveryResult(t, f.child, result)
	if outcome.err != nil || outcome.reference.Session.SessionID != "thread-1" || outcome.reference.Correlation.SessionID != "thread-1" {
		t.Fatalf("failed to adopt child: %+v", outcome)
	}
	s := f.supervisor
	requireReviewSummary(t, s, "initialized")
	requireReviewSummary(t, s, "turn_started")
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, f.child, "completed", "enter", reviewEnterItem, "Review changes")
	requireReviewSummary(t, s, "item_completed")
	sendNotification(t, f.child, "thread/status/changed", `{"threadId":"thread-1","status":{"type":"active"}}`)
	requireReviewSummary(t, s, "thread_active")
	reviewNativeStart(t, f.child, "thread-1", "engine-turn")
	requireReviewSummary(t, s, "turn_started")
	reviewItem(t, f.child, "started", "exit", reviewExitItem, "Result")
	requireReviewSummary(t, s, "item_started")
	reviewItem(t, f.child, "completed", "exit", reviewExitItem, "Result")
	requireReviewSummary(t, s, "item_completed")
	sendNotification(t, f.child, "thread/status/changed", `{"threadId":"thread-1","status":{"type":"idle"}}`)
	sendNotification(t, f.child, "turn/completed", `{"threadId":"thread-1","turn":{"id":"review-turn","status":"completed"}}`)
	requireReviewSummary(t, s, "turn_completed")
	requireReviewSummary(t, s, "thread_idle")
	if text, ok := s.CompletedTurnTextFor(outcome.reference.Correlation); !ok || text != "Result" {
		t.Fatalf("missing child result: %q", text)
	}
	evidence := s.RecoveryEvidence()
	raw, err := f.snapshots.Load(ctx, evidence)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := parseSnapshot(raw, evidence)
	if err != nil || snapshot.Session != outcome.reference.Session || !snapshot.PersistenceConfirmed {
		t.Fatalf("missing child snapshot: %+v, %v", snapshot, err)
	}
	after, _ := f.snapshots.Load(ctx, f.parent.RecoveryEvidence)
	afterAudit, _ := f.audits.Load(ctx, f.parent.RecoveryEvidence)
	if !bytes.Equal(before, after) || !bytes.Equal(audit, afterAudit) {
		t.Fatal("detached review changed parent evidence")
	}
}

func TestDetachedReviewStopUsesChildInterruptID(t *testing.T) {
	f := newChildFixture(t, true, true)
	result := beginDetachedReview(t, f, func() error { return nil }, f.policy.Model)
	resumeReviewParent(t, f, result)
	_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "review/start", 8)
	acknowledgeInterrupt(t, f.child, 8, reviewReply("thread-1"))
	outcome := awaitRecoveryResult(t, f.child, result)
	if outcome.err != nil {
		t.Fatal(outcome.err)
	}
	requireReviewSummary(t, f.supervisor, "initialized")
	requireReviewSummary(t, f.supervisor, "turn_started")
	checkReviewCancellation(t, f.supervisor, f.child, f.scanner, outcome.reference, 9)
}

func TestDetachedReviewRejectsDriftAndWrongChild(t *testing.T) {
	for _, scenario := range []string{"model override", "claim rejected", "parent returned", "provisional returned"} {
		t.Run(scenario, func(t *testing.T) {
			f := newChildFixture(t, true, true)
			model := f.policy.Model
			if scenario == "model override" {
				model = "wrong-model"
			}
			var claims atomic.Int32
			result := beginDetachedReview(t, f, func() error {
				claims.Add(1)
				if scenario == "claim rejected" {
					return errors.New("stop")
				}
				return nil
			}, model)
			if scenario != "model override" {
				resumeReviewParent(t, f, result)
				if scenario != "claim rejected" {
					_ = awaitRecoveryRPC(t, f.child, f.scanner, result, "review/start", 8)
					thread := "parent-thread"
					if scenario == "provisional returned" {
						thread = "provisional-child"
					}
					acknowledgeInterrupt(t, f.child, 8, reviewReply(thread))
				}
			}
			outcome := awaitRecoveryResult(t, f.child, result)
			if outcome.err == nil || outcome.reference != (LifecycleReference{}) {
				t.Fatalf("unsafe review accepted: %+v", outcome)
			}
			if scenario == "model override" && claims.Load() != 0 {
				t.Fatal("model override reached dispatch")
			}
			if scenario == "claim rejected" && !errors.Is(outcome.err, ErrClaimRejected) {
				t.Fatalf("unexpected claim failure: %v", outcome.err)
			}
		})
	}
}

func TestDetachedReviewLaunchOptions(t *testing.T) {
	policy, err := AgentLifecyclePolicy(t.TempDir(), "gpt-5.4", "low", true)
	if err != nil {
		t.Fatal(err)
	}
	launcher, err := DetachedReviewLauncher("codex", policy)
	if err != nil || !launcher.pinnedDetachedReview(policy) {
		t.Fatalf("valid launch failed: %v", err)
	}
	alternate := policy
	alternate.Workspace = t.TempDir()
	if launcher.pinnedDetachedReview(alternate) || (HostLauncher{}).pinnedDetachedReview(policy) {
		t.Fatal("detached review accepted unpinned process settings")
	}
	want := []string{
		"-c", `model_provider="openai"`, "-c", `model="gpt-5.4"`,
		"-c", `review_model="gpt-5.4"`, "-c", `model_reasoning_effort="low"`,
	}
	if !reflect.DeepEqual(detachedReviewOptions(policy), want) {
		t.Fatal("missing detached review settings")
	}
	policy.Model = "invalid\"model"
	if _, err := DetachedReviewLauncher("codex", policy); err == nil {
		t.Fatal("invalid model reached launcher")
	}
}
