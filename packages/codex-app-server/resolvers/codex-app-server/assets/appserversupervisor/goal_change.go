package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"sync/atomic"
)

// ThreadGoalChange binds a metadata change to the exact inspected goal.
// An empty Expected requires the selected thread to have no goal.
type ThreadGoalChange struct {
	Thread       string
	Expected     string
	Action       string
	Objective    string
	BudgetAction string
	TokenBudget  int64
}

// Validate admits only explicit changes that cannot start an active goal.
func (request ThreadGoalChange) Validate() error {
	if !validID(request.Thread) || !validToolText(request.Expected, maxInspectionMessageBytes) {
		return errInvalidThreadAction
	}
	switch request.Action {
	case "clear", "pause", "complete":
		if request.Expected == "" || request.Objective != "" || request.BudgetAction != "" || request.TokenBudget != 0 {
			return errInvalidThreadAction
		}
	case "save_paused":
		if request.Objective == "" || strings.TrimSpace(request.Objective) != request.Objective ||
			strings.ContainsRune(request.Objective, '\r') || !validToolText(request.Objective, 3072) {
			return errInvalidThreadAction
		}
		switch request.BudgetAction {
		case "set":
			if request.TokenBudget <= 0 || uint64(request.TokenBudget) > maxSafeEventCounter {
				return errInvalidThreadAction
			}
		case "", "remove":
			if request.TokenBudget != 0 || request.BudgetAction == "remove" && request.Expected == "" {
				return errInvalidThreadAction
			}
		default:
			return errInvalidThreadAction
		}
	default:
		return errInvalidThreadAction
	}
	return nil
}

// ApplyThreadGoalChange uses a private metadata session. It never loads
// conversation history, enables goals, resumes a thread or submits a turn.
func ApplyThreadGoalChange(ctx context.Context, executable, workspace string, request ThreadGoalChange) error {
	clean, ok := boundedLocalPath(workspace)
	if !ok {
		return errInvalidThreadAction
	}
	launcher := inspectionLauncher(executable)
	launcher.inspectSection = InspectThreadGoal
	return applyThreadGoalChange(ctx, launcher, clean, request)
}

func applyThreadGoalChange(parent context.Context, launcher Launcher, workspace string, request ThreadGoalChange) error {
	if err := request.Validate(); err != nil {
		return err
	}
	observer := &goalChangeObserver{request: request, receipt: make(chan *threadGoal, 1)}
	supervisor, err := newInspectionSupervisor(launcher, observer)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(parent, inspectionDeadline)
	defer cancel()
	if err = supervisor.Start(ctx); err == nil {
		err = supervisor.changeGoal(ctx, workspace, observer)
	}
	shutdownErr := supervisor.shutdownInspection()
	if err == nil && shutdownErr != nil {
		return errors.Join(ErrThreadActionConfirmed, shutdownErr)
	}
	return errors.Join(err, shutdownErr)
}

func (s *Supervisor) checkGoalScope(ctx context.Context, client *protocolClient, workspace, threadID string) error {
	raw, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{"threadId": threadID, "includeTurns": false})
	if err != nil {
		return err
	}
	thread, err := scopedInspectionThread(raw, workspace, threadID)
	if err != nil || !inactiveInspectionThread(thread) {
		return errStaleThreadAction
	}
	return nil
}

func (s *Supervisor) readCurrentGoal(ctx context.Context, client *protocolClient, threadID string) (*threadGoal, error) {
	raw, err := s.lifecycleRequest(ctx, client, "thread/goal/get", map[string]any{"threadId": threadID})
	if err != nil {
		return nil, err
	}
	return readGoalReply(raw, threadID)
}

func (s *Supervisor) changeGoal(ctx context.Context, workspace string, observer *goalChangeObserver) error {
	client, ready := s.lifecycleReady()
	if !ready || s.Initialization().ProviderVersion != "0.144.1" {
		return ErrLifecycleUnavailable
	}
	request := observer.request
	if err := s.checkGoalScope(ctx, client, workspace, request.Thread); err != nil {
		return err
	}
	before, err := s.readCurrentGoal(ctx, client, request.Thread)
	if err != nil {
		return err
	}
	if before == nil {
		if request.Expected != "" {
			return errStaleThreadAction
		}
	} else {
		options, err := goalOptions(*before)
		if err != nil || options[0].Text != request.Expected {
			return errStaleThreadAction
		}
	}

	method, params := request.writeParams()
	writeCtx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	reply, err := client.requestThreadAction(writeCtx, method, params, func() error {
		observer.started.Store(true)
		return nil
	})
	if err != nil {
		if !observer.started.Load() || errors.Is(err, ErrClaimRejected) {
			return err
		}
		return errors.Join(ErrThreadActionUnconfirmed, err)
	}
	confirmed, ok := request.confirmReply(before, reply)
	if !ok {
		return ErrThreadActionUnconfirmed
	}
	select {
	case notice := <-observer.receipt:
		if !reflect.DeepEqual(confirmed, notice) {
			return ErrThreadActionUnconfirmed
		}
	case <-client.done:
		return ErrThreadActionUnconfirmed
	case <-writeCtx.Done():
		return ErrThreadActionUnconfirmed
	}
	after, err := s.readCurrentGoal(ctx, client, request.Thread)
	if err != nil || !reflect.DeepEqual(confirmed, after) {
		return ErrThreadActionUnconfirmed
	}
	if err := s.checkGoalScope(ctx, client, workspace, request.Thread); err != nil {
		return ErrThreadActionUnconfirmed
	}
	return nil
}

func (request ThreadGoalChange) writeParams() (string, map[string]any) {
	params := map[string]any{"threadId": request.Thread}
	if request.Action == "clear" {
		return "thread/goal/clear", params
	}
	params["status"] = "paused"
	if request.Action == "complete" {
		params["status"] = "complete"
	}
	if request.Action == "save_paused" {
		params["objective"] = request.Objective
		switch request.BudgetAction {
		case "set":
			params["tokenBudget"] = request.TokenBudget
		case "remove":
			params["tokenBudget"] = nil
		}
	}
	return "thread/goal/set", params
}

func (request ThreadGoalChange) confirmReply(before *threadGoal, raw json.RawMessage) (*threadGoal, bool) {
	if request.Action == "clear" {
		fields, ok := objectFields(raw, "cleared")
		return nil, ok && string(fields["cleared"]) == "true"
	}
	goal, err := readGoalReply(raw, request.Thread)
	if err != nil || goal == nil {
		return nil, false
	}
	status := "Paused"
	if request.Action == "complete" {
		status = "Complete"
	}
	var budget *int64
	objective := request.Objective
	if before != nil {
		budget = before.TokenBudget
		if objective == "" {
			objective = before.Objective
		}
	}
	switch request.BudgetAction {
	case "set":
		budget = &request.TokenBudget
	case "remove":
		budget = nil
	}
	return goal, goal.Status == status && goal.Objective == objective && reflect.DeepEqual(goal.TokenBudget, budget)
}

type goalChangeObserver struct {
	request  ThreadGoalChange
	started  atomic.Bool
	receipt  chan *threadGoal
	notices  int
	received bool
}

func (o *goalChangeObserver) handleNotification(method string, raw json.RawMessage) DisconnectReason {
	o.notices++
	if o.notices > maxInspectionNotices {
		return DisconnectUnsupportedEvent
	}
	if reason := inspectionPassiveNotice(method, raw); reason != DisconnectUnsupportedEvent {
		return reason
	}
	if !o.started.Load() || o.received {
		return DisconnectEventOrdering
	}
	fields, ok := objectFields(raw, "threadId", "turnId", "goal")
	var id string
	if !ok || json.Unmarshal(fields["threadId"], &id) != nil || id != o.request.Thread {
		return DisconnectCorrelationMismatch
	}
	var goal *threadGoal
	if o.request.Action == "clear" {
		if method != "thread/goal/cleared" || len(fields) != 1 {
			return DisconnectUnsupportedEvent
		}
	} else {
		if method != "thread/goal/updated" || len(fields["turnId"]) != 0 && string(fields["turnId"]) != "null" {
			return DisconnectUnsupportedEvent
		}
		value, err := parseThreadGoal(fields["goal"], id)
		if err != nil {
			return DisconnectMalformedEnvelope
		}
		goal = &value
	}
	o.received = true
	o.receipt <- goal
	return ""
}
