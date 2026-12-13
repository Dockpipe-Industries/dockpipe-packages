package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync/atomic"
	"time"
	"unicode"
)

var (
	// ErrThreadActionUnconfirmed indicates that the native write may have
	// happened. Recheck the provider's state before attempting another action.
	ErrThreadActionUnconfirmed = errors.New("codex thread action could not be confirmed")
	// ErrThreadActionConfirmed accompanies a shutdown error only after the
	// native reply and matching notice have already confirmed the write.
	ErrThreadActionConfirmed = errors.New("codex thread action was confirmed")
	errInvalidThreadAction   = errors.New("invalid codex thread action")
	errStaleThreadAction     = errors.New("codex thread selection changed or is active")
)

// ThreadActionRequest identifies one reviewed selection from an active or
// archived title-list page. Expected is the exact title and timestamp option.
type ThreadActionRequest struct {
	Action             string
	Thread             string
	Expected           string
	Name               string
	Search             string
	Cursor             string
	IncludeDescendants bool // Confirms the native archive cascade for this thread.
}

type threadActionOperation struct {
	section      InspectionSection
	method       string
	notification string
}

func threadActionOperationFor(action string) (threadActionOperation, bool) {
	switch action {
	case "archive":
		return threadActionOperation{InspectThreads, "thread/archive", "thread/archived"}, true
	case "restore":
		return threadActionOperation{InspectArchivedThreads, "thread/unarchive", "thread/unarchived"}, true
	case "rename":
		return threadActionOperation{InspectThreads, "thread/name/set", "thread/name/updated"}, true
	default:
		return threadActionOperation{}, false
	}
}

// Validate checks the action target, exact reviewed row, and title-list query.
func (request ThreadActionRequest) Validate() error {
	operation, ok := threadActionOperationFor(request.Action)
	if !ok || !validID(request.Thread) || !validExpectedThreadOption(request.Expected) ||
		request.IncludeDescendants != (request.Action == "archive") {
		return errInvalidThreadAction
	}
	if request.Action == "rename" {
		if !validThreadActionName(request.Name) {
			return errInvalidThreadAction
		}
	} else if request.Name != "" {
		return errInvalidThreadAction
	}
	if err := (InspectionRequest{Section: operation.section, Search: request.Search}).Validate(); err != nil {
		return errInvalidThreadAction
	}
	if request.Cursor != "" && !validInspectionCursor(request.Cursor) {
		return ErrInspectionCursor
	}
	return nil
}

func validExpectedThreadOption(value string) bool {
	const timestampBytes = len("2006-01-02T15:04:05Z")
	if len(value) > maxInspectionThreadTitle+1+timestampBytes {
		return false
	}
	title, timestamp, found := strings.Cut(value, "\n")
	if !found || title == "" || title != inspectionThreadTitle(title, maxInspectionThreadTitle) || len(timestamp) != timestampBytes {
		return false
	}
	updated, err := time.Parse(time.RFC3339, timestamp)
	return err == nil && updated.Unix() >= 0 && updated.UTC().Format(time.RFC3339) == timestamp
}

func validThreadActionName(name string) bool {
	if name == "" || len(name) > maxInspectionThreadTitle ||
		name != inspectionThreadTitle(name, maxInspectionThreadTitle) {
		return false
	}
	for _, character := range name {
		if !unicode.IsPrint(character) {
			return false
		}
	}
	return true
}

// ApplyThreadAction runs one native metadata action on a freshly checked
// workspace thread. Startup uses the inspection sandbox and private stdio.
func ApplyThreadAction(parent context.Context, executable, workspace string, request ThreadActionRequest) error {
	cleanWorkspace, valid := boundedLocalPath(workspace)
	if !valid {
		return errInvalidThreadAction
	}
	return applyThreadAction(parent, inspectionLauncher(executable), cleanWorkspace, request)
}

func applyThreadAction(parent context.Context, launcher Launcher, workspace string, request ThreadActionRequest) error {
	if err := request.Validate(); err != nil {
		return err
	}
	operation, _ := threadActionOperationFor(request.Action)
	observation := &threadActionObservation{request: request, operation: operation, confirmed: make(chan struct{})}
	supervisor, err := newInspectionSupervisor(launcher, observation)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(parent, inspectionDeadline)
	defer cancel()
	err = supervisor.Start(ctx)
	if err == nil {
		err = supervisor.applyThreadAction(ctx, workspace, observation)
	}
	shutdownErr := supervisor.shutdownInspection()
	if err == nil && shutdownErr != nil {
		return errors.Join(ErrThreadActionConfirmed, shutdownErr)
	}
	return errors.Join(err, shutdownErr)
}

func (s *Supervisor) applyThreadAction(ctx context.Context, workspace string, observation *threadActionObservation) error {
	client, ready := s.lifecycleReady()
	if !ready {
		return ErrLifecycleUnavailable
	}
	request := observation.request
	listRequest := InspectionRequest{Section: observation.operation.section, Search: request.Search}
	page, err := s.inspectThreadList(ctx, client, workspace, listRequest, request.Cursor)
	if err != nil {
		return err
	}
	matched := false
	for _, option := range page.Options {
		if option.ID == request.Thread && option.Text == request.Expected {
			matched = true
			break
		}
	}
	if !matched {
		return errStaleThreadAction
	}
	metadata, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{
		"threadId": request.Thread, "includeTurns": false,
	})
	if err != nil {
		return err
	}
	// Keep the reviewed timestamp from the state database list. A native
	// metadata read can report a different rollout timestamp for this thread.
	thread, err := scopedInspectionThread(metadata, workspace, request.Thread)
	reviewedTitle, _, _ := strings.Cut(request.Expected, "\n")
	if err != nil || !inactiveInspectionThread(thread) || thread.displayTitle() != reviewedTitle {
		return errStaleThreadAction
	}

	actionCtx, cancel := context.WithTimeout(ctx, s.deadlines.Request)
	defer cancel()
	params := map[string]any{"threadId": request.Thread}
	if request.Action == "rename" {
		params["name"] = request.Name
	}
	reply, err := client.requestThreadAction(actionCtx, observation.operation.method, params, func() error {
		observation.mayDispatch.Store(true)
		return nil
	})
	if err != nil {
		if errors.Is(err, ErrClaimRejected) {
			return err
		}
		return errors.Join(err, ErrThreadActionUnconfirmed)
	}
	if !validThreadActionReply(reply, workspace, request) {
		return ErrThreadActionUnconfirmed
	}
	return observation.waitConfirmation(actionCtx, client.done)
}

func inactiveInspectionThread(thread inspectionThread) bool {
	return emptyInspectionTurns(thread.Turns) && inactiveThreadActionStatus(thread.Status)
}

func inactiveThreadActionStatus(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "type")
	if !ok {
		return false
	}
	var status string
	return json.Unmarshal(fields["type"], &status) == nil && (status == "idle" || status == "notLoaded")
}

func validThreadActionReply(raw json.RawMessage, workspace string, request ThreadActionRequest) bool {
	if request.Action == "restore" {
		if _, exact := objectFields(raw, "thread"); !exact {
			return false
		}
		thread, err := scopedInspectionThread(raw, workspace, request.Thread)
		return err == nil && inactiveInspectionThread(thread)
	}
	_, empty := objectFields(raw)
	return empty
}

type threadActionObservation struct {
	request     ThreadActionRequest
	operation   threadActionOperation
	mayDispatch atomic.Bool
	confirmed   chan struct{}
	notices     int
}

// The caller has validated the reply. Preserve an already matched notice
// when the reader closes the transport immediately afterward.
func (o *threadActionObservation) waitConfirmation(ctx context.Context, disconnected <-chan struct{}) error {
	select {
	case <-o.confirmed:
		return nil
	case <-disconnected:
	case <-ctx.Done():
	}
	select {
	case <-o.confirmed:
		return nil
	default:
		return errors.Join(ctx.Err(), ErrThreadActionUnconfirmed)
	}
}

func (o *threadActionObservation) handleNotification(method string, raw json.RawMessage) DisconnectReason {
	o.notices++
	if o.notices > maxInspectionNotices {
		return DisconnectUnsupportedEvent
	}
	if reason := inspectionPassiveNotice(method, raw); reason != DisconnectUnsupportedEvent {
		return reason
	}
	var allowed []string
	switch method {
	case "thread/status/changed":
		allowed = []string{"threadId", "status"}
	case o.operation.notification:
		if !o.mayDispatch.Load() {
			return DisconnectEventOrdering
		}
		allowed = []string{"threadId"}
		if o.request.Action == "rename" {
			allowed = append(allowed, "threadName")
		}
	default:
		return DisconnectUnsupportedEvent
	}
	fields, ok := objectFields(raw, allowed...)
	if !ok {
		return DisconnectMalformedEnvelope
	}
	var threadID string
	if json.Unmarshal(fields["threadId"], &threadID) != nil || !validID(threadID) {
		return DisconnectCorrelationMismatch
	}
	if threadID != o.request.Thread {
		if method == "thread/archived" && o.request.IncludeDescendants {
			// The native cascade can emit a separate archive notice for
			// each descendant. Only the selected thread confirms the action.
			return ""
		}
		return DisconnectCorrelationMismatch
	}
	if method == "thread/status/changed" {
		if !inactiveThreadActionStatus(fields["status"]) {
			return DisconnectUnsupportedLifecycle
		}
		return ""
	}
	if o.request.Action == "rename" {
		var name string
		if json.Unmarshal(fields["threadName"], &name) != nil || name != o.request.Name {
			return DisconnectCorrelationMismatch
		}
	}
	select {
	case <-o.confirmed:
		return DisconnectEventOrdering
	default:
		close(o.confirmed)
		return ""
	}
}
