package appserversupervisor

import (
	"context"
	"errors"
	"testing"
)

func TestManualCompaction(t *testing.T) {
	for _, test := range []struct {
		name         string
		early        bool
		status       string
		completeItem bool
	}{
		{"late start", false, "completed", true},
		{"early start", true, "completed", true},
		{"wrong thread", false, "mismatch", false},
		{"cancelled", false, "interrupted", false},
		{"provider failure", false, "failed", false},
		{"missing item completion", true, "completed", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			config := testInitialization()
			config.StableWire = true
			config.ManualCompaction = true
			config.ToolProgress = true
			s, child, scanner := initializedLifecycleWithActivity(t, config, nil)
			_, _, _, policy, thread := startReadOnlyThreadFixture(t, s, child, scanner)
			_, err := s.StartCompactionWithClaim(context.Background(), thread, policy, func() error {
				return errors.New("expired")
			})
			if !errors.Is(err, ErrClaimRejected) || s.TurnStartPending() {
				t.Fatalf("claim rejection = %v", err)
			}

			started := make(chan reviewStartResult, 1)
			go func() {
				turn, err := s.StartCompactionWithClaim(context.Background(), thread, policy, func() error {
					return nil
				})
				started <- reviewStartResult{turn, err}
			}()
			params := requestParams(t, lifecycleRequest(t, scanner, "thread/compact/start", 6))
			if len(params) != 1 || params["threadId"] != "thread-1" {
				t.Fatalf("unexpected compaction params %v", params)
			}
			if test.early {
				reviewNativeStart(t, child, "thread-1", "compact-turn")
			}
			acknowledgeInterrupt(t, child, 6, "{}")
			if test.status == "mismatch" {
				reviewNativeStart(t, child, "thread-2", "compact-turn")
				if result := <-started; result.err == nil {
					t.Fatal("accepted compaction on another thread")
				}
				requireReviewDisconnect(t, s, DisconnectCorrelationMismatch)
				return
			}
			if !test.early {
				reviewNativeStart(t, child, "thread-1", "compact-turn")
			}
			result := <-started
			if result.err != nil || result.turn.Correlation.InteractionID != "compact-turn" {
				t.Fatalf("start = %+v", result)
			}
			requireReviewSummary(t, s, "turn_started")
			requireReviewSummary(t, s, "turn_started")
			item := map[string]any{
				"threadId": "thread-1", "turnId": "compact-turn",
				"item": map[string]string{"type": "contextCompaction", "id": "compact-item"},
			}
			sendStableFixture(t, child, "item/started", item)
			requireReviewSummary(t, s, "item_started")
			if test.status == "interrupted" {
				cancelled := make(chan error, 1)
				go func() {
					cancelled <- s.Cancel(context.Background(), cancellationIntent(result.turn))
				}()
				requireReviewSummary(t, s, "cancellation_requested")
				params := requestParams(t, lifecycleRequest(t, scanner, "turn/interrupt", 7))
				if params["threadId"] != "thread-1" || params["turnId"] != "compact-turn" {
					t.Fatalf("incorrect interrupt scope %v", params)
				}
				acknowledgeInterrupt(t, child, 7, "{}")
				if err := <-cancelled; err != nil {
					t.Fatal(err)
				}
			}
			if test.completeItem {
				sendStableFixture(t, child, "item/completed", item)
				requireReviewSummary(t, s, "item_completed")
			}
			sendStableFixture(t, child, "turn/completed", map[string]any{
				"threadId": "thread-1", "turn": map[string]string{"id": "compact-turn", "status": test.status},
			})
			if test.status == "completed" && !test.completeItem {
				requireReviewDisconnect(t, s, DisconnectEventOrdering)
				return
			}
			if test.status == "interrupted" {
				requireReviewSummary(t, s, "cancelled")
				return
			}
			requireReviewSummary(t, s, "turn_"+test.status)
		})
	}
}
