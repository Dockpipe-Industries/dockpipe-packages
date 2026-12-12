package main

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"syscall"
	"time"

	"dockpipe.packages/codex-app-server/appserversupervisor"
	"dockpipe.packages/codex-app-server/providersession"
)

const (
	providerName            = "codex"
	providerRequestDeadline = 90 * time.Second
	idleDeadline            = 4 * time.Second
	approvalCancelDeadline  = 4 * time.Second
	steerCancelGrace        = 500 * time.Millisecond
)

type setupResult struct {
	turn      appserversupervisor.LifecycleReference
	attempted bool
	err       error
	claim     *dispatchClaim
}

type turnPrompt struct {
	text   string
	images appserversupervisor.InlineImages
}

type adapter struct {
	start       promptDispatch
	supervisor  *appserversupervisor.Supervisor
	policy      appserversupervisor.LifecyclePolicy
	output      *outputStream
	claim       idleClaim
	reservation *idleReservation
	state       string
	thread      string
	model       string
	reasoning   string
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, stopOutput := context.WithCancel(ctx)
	defer stopOutput()
	output := newOutputStream(os.Stdout, stopOutput)
	result := run(ctx, os.Stdin, output)
	output.write(result)
	if flushed := output.close(); !flushed || result.unconfirmedShutdown {
		os.Exit(1)
	}
}

func run(ctx context.Context, input io.Reader, output *outputStream) outputMessage {
	scanner := newScanner(input)
	first := make(chan bool, 1)
	go func() { first <- scanner.Scan() }()
	select {
	case <-ctx.Done():
		return terminal("cancelled", "")
	case present := <-first:
		if !present {
			return terminal("failure", "A start request is required.")
		}
	}
	if ctx.Err() != nil {
		return terminal("cancelled", "")
	}
	line := scanner.Bytes()
	request, err := decodeMessage(line)
	if err != nil || request.Version != 1 {
		return terminal("failure", "Invalid Codex adapter request.")
	}
	var prompt turnPrompt
	var inspectionRequest appserversupervisor.InspectionRequest
	var inspectionCursor string
	switch request.Operation {
	case "start":
		if request.Section != "" || request.Choice != nil || request.Search != nil || request.Cursor != nil || !validText(request.Prompt) ||
			(request.Model != "" && !identifier.MatchString(request.Model)) ||
			(request.Reasoning != "" && !identifier.MatchString(request.Reasoning)) ||
			(request.Thread != "" && !identifier.MatchString(request.Thread)) {
			return terminal("failure", "Invalid Codex start request.")
		}
		if request.Images != nil && len(line) > maxMultiImageRequestBytes {
			return terminal("failure", "The complete multiple-image request exceeds 1 MiB.")
		}
		images, err := request.inlineImages()
		if err != nil {
			return terminal("failure", "Codex requires valid inline PNG or JPEG images within the attachment limits.")
		}
		prompt = turnPrompt{text: request.Prompt, images: images}
		request.Image = nil
		request.Images = nil
	case "inspect":
		if request.Prompt != "" || request.Model != "" ||
			request.Reasoning != "" || request.ReadOnly || request.ID != "" ||
			request.Text != nil || request.Choice != nil || request.Allow != nil || request.Image != nil || request.Images != nil || request.TerminalOutput {
			return terminal("failure", "Invalid Codex inspection request.")
		}
		inspectionRequest, inspectionCursor, err = request.inspectionRequest()
		if err != nil {
			return terminal("failure", "Invalid Codex inspection request.")
		}
	default:
		return terminal("failure", "Invalid Codex adapter operation.")
	}

	workspace, err := os.Getwd()
	if err != nil {
		return terminal("failure", "Could not determine the current workspace.")
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return terminal("failure", "Could not resolve the current workspace.")
	}
	codex, err := codexExecutable()
	if err != nil {
		return terminal("failure", err.Error())
	}
	if request.Operation == "inspect" {
		return inspect(ctx, scanner, workspace, codex, inspectionRequest, inspectionCursor, output)
	}
	adapter, err := newAdapter(request, workspace, codex, output)
	if err != nil {
		return terminal("failure", err.Error())
	}

	childCtx, stop := context.WithCancel(context.Background())
	defer stop()
	controls := make(chan inputMessage, 1)
	go func() {
		defer close(controls)
		for scanner.Scan() {
			message, err := decodeMessage(scanner.Bytes())
			if err != nil {
				return
			}
			if message.Image != nil || message.Images != nil || message.TerminalOutput || message.Search != nil || message.Cursor != nil || message.Thread != "" {
				continue
			}
			select {
			case controls <- message:
			case <-childCtx.Done():
				return
			}
		}
	}()
	return adapter.run(ctx, childCtx, prompt, controls)
}

func codexExecutable() (string, error) {
	if selected := os.Getenv("DOCKPIPE_AGENTS_CODEX_BIN"); selected != "" {
		if !filepath.IsAbs(selected) {
			return "", errors.New("The selected Codex executable must have an absolute path.")
		}
		return filepath.Clean(selected), nil
	}
	executable, err := exec.LookPath("codex")
	if err != nil {
		return "", errors.New("The Codex CLI was not found on PATH.")
	}
	absolute, err := filepath.Abs(executable)
	if err != nil {
		return "", errors.New("Could not resolve the Codex executable.")
	}
	return absolute, nil
}

func newAdapter(request inputMessage, workspace, codex string, output *outputStream) (*adapter, error) {
	state, err := sessionDirectory(request.StateDir, workspace)
	if err != nil {
		return nil, errors.New("Could not open private Codex continuation state.")
	}
	process, err := randomRef()
	if err != nil {
		return nil, errors.New("Could not create a supervision identity.")
	}
	model := request.Model
	if model == "" {
		model = appserversupervisor.PinnedModel
	}
	claim := idleClaim{Evidence: "evidence-" + process, Directory: process, Model: model, Reasoning: appserversupervisor.PinnedReasoningEffort, ReadOnly: request.ReadOnly}
	var reservation *idleReservation
	session := providersession.SessionRef{Provider: providerName, SessionID: "session-" + process}
	if request.Thread != "" {
		reservation, err = reserveIdle(claimPath(state, workspace, request.Thread), process, request)
		if err != nil {
			return nil, errors.New("This thread has no verified idle state for the requested workspace and policy.")
		}
		claim = reservation.claim
		claim.Directory = process
		session.SessionID = request.Thread
	}
	policy, err := appserversupervisor.AgentLifecyclePolicy(workspace, claim.Model, claim.Reasoning, claim.ReadOnly)
	if err != nil {
		return nil, errors.Join(errors.New("The requested Codex workspace or model policy is invalid."), reservation.finish(true))
	}
	deadlines := appserversupervisor.Deadlines{Startup: 15 * time.Second, Request: providerRequestDeadline, Liveness: 3 * time.Minute, Shutdown: 1500 * time.Millisecond, Kill: 2 * time.Second}
	initialization := appserversupervisor.InitializationConfig{
		SchemaVersion: "v2", RequiredCapabilities: []string{"stableV2"}, ClientName: "dockpipe-agents", ClientVersion: "0.1.0",
		Model: appserversupervisor.PinnedModel, ReasoningEffort: appserversupervisor.PinnedReasoningEffort, StableWire: true,
	}
	identity := appserversupervisor.DurableIdentity{RecoveryEvidence: claim.Evidence, ProcessIncarnationID: "process-" + process, ConnectionID: "connection-" + process}
	launcher := appserversupervisor.HostLauncher{Executable: codex, Args: []string{"app-server", "--stdio"}, ReadOnly: claim.ReadOnly, StableWire: true}
	current := evidenceDirectory(state, claim.Directory)
	snapshots := stagedStore{current: appserversupervisor.FileSnapshotStore{Root: filepath.Join(current, "snapshots")}}
	audit := stagedStore{current: appserversupervisor.FileAuditStore{Root: filepath.Join(current, "audit")}}
	if reservation != nil {
		prior := evidenceDirectory(state, reservation.claim.Directory)
		snapshots.prior = appserversupervisor.FileSnapshotStore{Root: filepath.Join(prior, "snapshots")}
		audit.prior = appserversupervisor.FileAuditStore{Root: filepath.Join(prior, "audit")}
	}
	supervisor, err := appserversupervisor.NewWithStoresAndIdentity(session, launcher, deadlines, initialization, snapshots, audit, identity)
	if err != nil || supervisor.SetActivitySink(output.activity) != nil {
		return nil, errors.Join(errors.New("Could not construct the Codex supervisor."), reservation.finish(true))
	}
	if request.TerminalOutput {
		if err := supervisor.SetTerminalSink(output.terminal); err != nil {
			return nil, errors.Join(err, reservation.finish(true))
		}
	}
	return &adapter{supervisor: supervisor, policy: policy, output: output, claim: claim, reservation: reservation, state: state, thread: request.Thread, model: request.Model, reasoning: request.Reasoning}, nil
}

func (a *adapter) setup(ctx context.Context, prompt turnPrompt) setupResult {
	var thread appserversupervisor.LifecycleReference
	var err error
	if a.thread == "" {
		if err := a.supervisor.Start(ctx); err != nil {
			return setupResult{err: err}
		}
		model, reasoning, selectionErr := a.supervisor.PreferredModelReasoning(ctx, a.model, a.reasoning)
		if selectionErr != nil {
			return setupResult{err: selectionErr}
		}
		a.policy, err = appserversupervisor.AgentLifecyclePolicy(a.policy.Workspace, model, reasoning, a.claim.ReadOnly)
		if err != nil {
			return setupResult{err: err}
		}
		a.claim.Model = model
		a.claim.Reasoning = reasoning
		if _, err := a.supervisor.SelectAgentPolicy(ctx, a.policy); err != nil {
			return setupResult{err: err}
		}
		thread, err = a.supervisor.StartThread(ctx, a.policy)
	} else {
		request := providersession.RecoveryRequest{
			Session: providersession.SessionRef{Provider: providerName, SessionID: a.thread}, RecoveryEvidence: a.claim.Evidence,
		}
		thread, _, err = a.supervisor.RecoverBaseline(ctx, request, a.policy)
	}
	if err != nil {
		return setupResult{err: err}
	}
	a.output.write(outputMessage{Type: "thread", Thread: thread.Session.SessionID})
	if err := ctx.Err(); err != nil {
		return setupResult{err: err}
	}
	claim := &dispatchClaim{}
	if a.reservation != nil {
		prepareCtx, cancel := context.WithTimeout(ctx, providerRequestDeadline)
		err := claim.prepare(prepareCtx, a.reservation)
		cancel()
		if err != nil {
			claim.seal()
			return setupResult{turn: thread, err: err, claim: claim}
		}
	}
	turn, err := a.supervisor.StartPromptImagesTurnWithClaim(ctx, thread, a.policy, prompt.text, prompt.images, func() error {
		if err := ctx.Err(); err != nil {
			return err
		}
		complete, started := claim.start(true)
		if !started {
			return context.Canceled
		}
		defer complete()
		if err := a.reservation.consume(); err != nil {
			return err
		}
		return a.start.commit()
	})
	commitStarted, _ := claim.seal()
	if turn.Session.SessionID == "" {
		turn.Session = thread.Session
	}
	attempted := commitStarted && !errors.Is(err, appserversupervisor.ErrClaimRejected)
	return setupResult{
		turn: turn, attempted: attempted, err: err, claim: claim,
	}
}

func (a *adapter) run(ctx, childCtx context.Context, prompt turnPrompt, controls <-chan inputMessage) outputMessage {
	return a.runTurn(ctx, childCtx, prompt, controls, a.supervisor.Events(), a.answer)
}

func (a *adapter) runTurn(ctx, childCtx context.Context,
	prompt turnPrompt,
	controls <-chan inputMessage,
	events <-chan providersession.Event,
	answerQuestion func(context.Context, providersession.UserInputResponse) <-chan error,
) outputMessage {
	setupCtx, stopSetup := context.WithCancel(childCtx)
	defer stopSetup()
	setup := make(chan setupResult, 1)
	go func() { setup <- a.setup(setupCtx, prompt) }()

	var active setupResult
	var approval *providersession.ApprovalRequest
	var pending <-chan error
	var pendingOperation string
	var decision <-chan error
	var pendingDecision string
	var queuedDecision *inputMessage
	var automaticDenial *providersession.ApprovalRequest
	var approvalAnswered bool
	var currentQuestion *question
	var answer <-chan error
	var pendingAnswerID string
	var awaitingAnswerResolution providersession.Correlation
	var completed outputMessage
	var disconnect string
	var knownIdle bool
	var cancelRequested bool
	var cancelling bool
	var awaitingCancelApproval bool
	var deferred *inputMessage
	var idleTimer *time.Timer
	var idleExpiry <-chan time.Time
	var approvalTimer *time.Timer
	var approvalExpiry <-chan time.Time
	var steerTimer *time.Timer
	var steerExpiry <-chan time.Time
	var questionTimer *time.Timer
	var questionExpiry <-chan time.Time
	defer func() {
		if approvalTimer != nil {
			approvalTimer.Stop()
		}
		if idleTimer != nil {
			idleTimer.Stop()
		}
		if steerTimer != nil {
			steerTimer.Stop()
		}
		if questionTimer != nil {
			questionTimer.Stop()
		}
	}()
	signals := ctx.Done()

	submitDecision := func(message inputMessage) {
		if approval == nil || approvalAnswered || message.ID != approval.Correlation.DecisionID || message.Allow == nil {
			return
		}
		if decision != nil {
			if queuedDecision == nil || queuedDecision.ID != message.ID {
				queuedDecision = &message
			}
			return
		}
		decision = a.control(childCtx, active.turn, message, approval)
		if decision != nil {
			pendingDecision = message.ID
			approvalAnswered = true
		}
	}
	answerHandoffPending := func() bool {
		return answer != nil || awaitingAnswerResolution.RequestID != ""
	}
	finishAnswerDelivery := func(err error) {
		answer = nil
		if err == nil {
			a.output.write(outputMessage{Type: "answer_received", ID: pendingAnswerID})
		} else if completed.Type == "" {
			stopSetup()
			completed = terminal("unknown", "The Codex answer could not be confirmed.")
		}
		if currentQuestion != nil && currentQuestion.id != pendingAnswerID && completed.Type == "" && !cancelRequested {
			currentQuestion.show(a.output)
		}
		pendingAnswerID = ""
	}
	handleEvent := func(event providersession.Event) {
		switch {
		case event.Kind == providersession.EventApprovalRequested:
			awaitingCancelApproval = false
			approval = event.Approval
			approvalAnswered = false
			details := a.supervisor.ApprovalPresentation(approval.Correlation)
			if cancelRequested || details == "" || !slices.Contains(approval.AllowedDecisions, providersession.DecisionApprove) {
				automaticDenial = approval
				approval = nil
			} else {
				a.output.write(outputMessage{Type: "approval", ID: approval.Correlation.DecisionID, Text: details})
			}
		case event.Kind == providersession.EventUserInputRequested:
			if cancelRequested || completed.Type != "" {
				return
			}
			question, err := a.loadQuestion(childCtx, *event.UserInput)
			if err != nil {
				stopSetup()
				completed = terminal("unknown", "The Codex question could not be verified.")
				return
			}
			currentQuestion = question
			if answer == nil {
				currentQuestion.show(a.output)
			}
		case event.Summary == "user_input_resolved":
			if awaitingAnswerResolution == event.Correlation {
				awaitingAnswerResolution = providersession.Correlation{}
			}
			if currentQuestion != nil && currentQuestion.prompt.Correlation == event.Correlation {
				currentQuestion = nil
			}
		case event.Summary == "approval_resolved":
			awaitingCancelApproval = false
			approval = nil
			approvalAnswered = false
			if approvalTimer != nil {
				approvalTimer.Stop()
				approvalTimer = nil
				approvalExpiry = nil
			}
		case event.Summary == "thread_idle":
			if completed.Type != "" {
				knownIdle = true
			}
		case event.Summary == "turn_completed" || event.Summary == "turn_failed" || event.Summary == "turn_interrupted" || event.State == providersession.StateCancelled:
			switch event.Summary {
			case "turn_completed":
				text, _ := a.supervisor.CompletedTurnText()
				a.output.completeText(text)
				completed = terminal("success", "")
			case "turn_failed":
				completed = terminal("failure", "Codex reported a failed turn.")
			default:
				completed = terminal("cancelled", "")
			}
			idleTimer = time.NewTimer(idleDeadline)
			idleExpiry = idleTimer.C
		case event.State == providersession.StateDisconnected:
			idleExpiry = nil
			disconnect = event.Summary
			if completed.Type == "" && setup == nil {
				completed = disconnectedTurn(disconnect, cancelRequested)
			}
		}
	}

	for completed.Type == "" || setup != nil || pendingDecision != "" || answer != nil || (!knownIdle && idleExpiry != nil) {
		waitingForAnswerHandoff := answerHandoffPending()
		if cancelRequested && completed.Type == "" {
			if waitingForAnswerHandoff {
				if questionTimer == nil {
					questionTimer = time.NewTimer(answerDeliveryDeadline)
					questionExpiry = questionTimer.C
				}
			} else if setup == nil && a.supervisor.State() == providersession.StateWaitingForUserInput {
				completed = terminal("unknown", "Cancellation closed the Codex session while it was waiting for an answer.")
				break
			}
		}
		if automaticDenial != nil && decision == nil && completed.Type == "" {
			correlation := automaticDenial.Correlation
			decision = dispatch(func() error {
				return a.supervisor.Decide(childCtx, providersession.ApprovalDecision{
					Correlation: correlation, Decision: providersession.DecisionDeny,
				})
			})
			automaticDenial = nil
		}
		if queuedDecision != nil && decision == nil && completed.Type == "" && !cancelRequested {
			message := *queuedDecision
			queuedDecision = nil
			submitDecision(message)
		}
		if cancelRequested && !waitingForAnswerHandoff && completed.Type == "" && pendingOperation == "steer" && pending != nil && steerTimer == nil {
			// The steer can still own the lifecycle lane. Keep receiving
			// events and controls while it has time to release the lane.
			steerTimer = time.NewTimer(steerCancelGrace)
			steerExpiry = steerTimer.C
		}
		if cancelRequested && (awaitingCancelApproval || (approvalAnswered && approval != nil)) && approvalTimer == nil {
			approvalTimer = time.NewTimer(approvalCancelDeadline)
			approvalExpiry = approvalTimer.C
		}
		if cancelRequested && !waitingForAnswerHandoff && !cancelling && !awaitingCancelApproval && setup == nil && pending == nil && decision == nil &&
			completed.Type == "" && !approvalAnswered {
			cancelling = true
			pending = a.cancel(childCtx, active.turn, approval)
			pendingOperation = "cancel"
			approval = nil
		}
		select {
		case <-signals:
			signals = nil
			cancelRequested = true
			if setup != nil && !waitingForAnswerHandoff {
				a.start.requestStop(stopSetup, a.supervisor.TurnStartPending)
			}
		case result := <-setup:
			a.start.finish()
			setup = nil
			active = result
			if result.err == nil && disconnect != "" && completed.Type == "" {
				completed = disconnectedTurn(disconnect, cancelRequested)
			}
			if result.err == nil && deferred != nil && !cancelRequested && completed.Type == "" && pending == nil {
				pending = a.control(childCtx, result.turn, *deferred, approval)
				if pending != nil {
					pendingOperation = deferred.Operation
				}
			}
			if result.err != nil && completed.Type == "" {
				switch {
				case result.attempted:
					completed = terminal("unknown", "The turn outcome could not be confirmed.")
				case cancelRequested:
					completed = terminal("cancelled", "")
				case errors.Is(result.err, appserversupervisor.ErrImageModelUnsupported):
					completed = terminal("failure", "The selected Codex model has not advertised image input.")
				default:
					completed = terminal("failure", "Codex could not start or verify the requested session.")
				}
			}
		case message, open := <-controls:
			if !open {
				controls = nil
			}
			if !open || message.Operation == "cancel" {
				cancelRequested = true
				if setup != nil && !waitingForAnswerHandoff {
					a.start.requestStop(stopSetup, a.supervisor.TurnStartPending)
				}
				continue
			}
			if message.Operation == "decision" {
				if completed.Type == "" && !cancelRequested {
					submitDecision(message)
				}
				continue
			}
			if message.Operation == "answer" {
				if completed.Type == "" && !cancelRequested && answer == nil && a.supervisor.State() == providersession.StateWaitingForUserInput {
					response, valid := currentQuestion.response(message)
					if valid {
						currentQuestion.answered = true
						pendingAnswerID = currentQuestion.id
						awaitingAnswerResolution = response.Correlation
						answer = answerQuestion(childCtx, response)
					}
				}
				continue
			}
			if setup != nil && deferred == nil {
				deferred = &message
			}
			if setup == nil && completed.Type == "" && pending == nil && !cancelRequested {
				pending = a.control(childCtx, active.turn, message, approval)
				if pending != nil {
					pendingOperation = message.Operation
				}
			}
		case err := <-pending:
			if pendingOperation == "steer" && steerTimer != nil {
				steerTimer.Stop()
				steerTimer = nil
				steerExpiry = nil
			}
			if pendingOperation == "cancel" && errors.Is(err, appserversupervisor.ErrCancellationApprovalPending) {
				cancelling = false
				awaitingCancelApproval = approval == nil && automaticDenial == nil
			}
			pending = nil
			pendingOperation = ""
		case err := <-decision:
			decision = nil
			if pendingDecision != "" && err == nil {
				a.output.write(outputMessage{Type: "decision_received", ID: pendingDecision})
			}
			pendingDecision = ""
		case err := <-answer:
			finishAnswerDelivery(err)
		case event := <-events:
			handleEvent(event)
		case <-idleExpiry:
			idleExpiry = nil
		case <-questionExpiry:
			questionExpiry = nil
			drainQuestionHandoff(events, handleEvent, answer, finishAnswerDelivery)
			if answerHandoffPending() && completed.Type == "" {
				stopSetup()
				if awaitingAnswerResolution.RequestID != "" {
					completed = terminal("unknown", "Codex did not resolve the submitted answer before cancellation.")
				} else {
					completed = terminal("unknown", "Codex resolved the submitted answer. The local answer receipt could not be confirmed before cancellation.")
				}
			}
			answer = nil
			pendingAnswerID = ""
		case <-steerExpiry:
			steerExpiry = nil
			if completed.Type == "" {
				if !consumeCompletedSteer(pending) {
					completed = terminal("unknown", "Cancellation closed the Codex session while a steering request was pending.")
					return a.finish(active, completed, knownIdle)
				}
				pending = nil
				pendingOperation = ""
			}
		case <-approvalExpiry:
			approvalExpiry = nil
			pendingDecision = ""
			if completed.Type == "" {
				completed = terminal("unknown", "Codex did not confirm the approval response before cancellation.")
			}
		}
	}

	return a.finish(active, completed, knownIdle)
}

func drainQuestionHandoff(events <-chan providersession.Event,
	handleEvent func(providersession.Event),
	answer <-chan error,
	finishAnswer func(error),
) {
	// The turn loop is the only event consumer. Take a finite snapshot so
	// newly published events cannot extend the cancellation budget.
	for queued := len(events); queued > 0; queued-- {
		handleEvent(<-events)
	}
	select {
	case err := <-answer:
		finishAnswer(err)
	default:
	}
}

func disconnectedTurn(reason string, cancelRequested bool) outputMessage {
	if reason == string(appserversupervisor.DisconnectApprovalDenied) && !cancelRequested {
		return terminal("failure", "The requested approval was declined.")
	}
	return terminal("unknown", "Codex disconnected before confirming the turn outcome.")
}

func (a *adapter) finish(active setupResult, completed outputMessage, knownIdle bool) outputMessage {
	shutdownCtx, stopShutdown := context.WithTimeout(context.Background(), 5*time.Second)
	defer stopShutdown()
	shutdownErr := a.supervisor.Shutdown(shutdownCtx)
	record := a.supervisor.ShutdownRecord()
	completed.unconfirmedShutdown = !errors.Is(shutdownErr, appserversupervisor.ErrNotStarted) &&
		(shutdownErr != nil || (record.ExitedAt.IsZero() && !record.NoChild))
	canClean := !completed.unconfirmedShutdown &&
		(errors.Is(shutdownErr, appserversupervisor.ErrNotStarted) || a.supervisor.WaitDisconnect(shutdownCtx) == nil)
	reservationErr, finalized := active.claim.finish(shutdownCtx, func() error {
		return a.finalizeContinuation(shutdownCtx, active, completed, knownIdle, canClean, shutdownErr)
	})
	if reservationErr != nil || !finalized {
		return continuationLost(completed)
	}
	return completed
}

func (a *adapter) finalizeContinuation(ctx context.Context, active setupResult, completed outputMessage, knownIdle, canClean bool, shutdownErr error) error {
	if !active.attempted {
		if canClean {
			discardAttempt(a.state, a.claim.Directory)
		}
		return a.reservation.finish(true)
	}
	if canClean && a.reservation != nil && a.reservation.phase == claimConsumed {
		discardAttempt(a.state, a.reservation.claim.Directory)
	}
	reservationErr := a.reservation.finish(false)
	if completed.Status == "unknown" || active.turn.Session.SessionID == "" {
		if canClean {
			discardAttempt(a.state, a.claim.Directory)
		}
		return reservationErr
	}
	if reservationErr != nil || shutdownErr != nil || !knownIdle || a.supervisor.VerifyIdleContinuation(ctx) != nil {
		if canClean {
			discardAttempt(a.state, a.claim.Directory)
		}
		return errors.New("Codex continuation could not be verified")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	path := claimPath(a.state, a.policy.Workspace, active.turn.Session.SessionID)
	if published, err := publishIdle(path, a.claim); err != nil {
		if canClean && !published {
			discardAttempt(a.state, a.claim.Directory)
		}
		return err
	}
	return nil
}

func continuationLost(completed outputMessage) outputMessage {
	if completed.Text != "" {
		completed.Text += " "
	}
	completed.Text += "Codex continuation could not be saved."
	return completed
}

// Stop can win the input select even when a previous steer has returned.
// Either result frees the lifecycle lock and permits a native interrupt.
func consumeCompletedSteer(result <-chan error) bool {
	select {
	case <-result:
		return true
	default:
		return false
	}
}

func (a *adapter) control(ctx context.Context, turn appserversupervisor.LifecycleReference, message inputMessage, approval *providersession.ApprovalRequest) <-chan error {
	switch message.Operation {
	case "steer":
		if message.Text != nil && validText(*message.Text) && a.supervisor.State() == providersession.StateRunning {
			return dispatch(func() error { return a.supervisor.SteerPromptTurn(ctx, turn, a.policy, *message.Text) })
		}
	case "decision":
		if approval == nil || message.ID != approval.Correlation.DecisionID || message.Allow == nil {
			return nil
		}
		choice := providersession.DecisionDeny
		if *message.Allow {
			choice = providersession.DecisionApprove
		}
		if slices.Contains(approval.AllowedDecisions, choice) {
			return dispatch(func() error {
				return a.supervisor.Decide(ctx, providersession.ApprovalDecision{Correlation: approval.Correlation, Decision: choice})
			})
		}
	}
	return nil
}

func (a *adapter) cancel(ctx context.Context, turn appserversupervisor.LifecycleReference, approval *providersession.ApprovalRequest) <-chan error {
	return dispatch(func() error {
		if approval != nil && a.supervisor.State() == providersession.StateWaitingForApproval {
			return a.supervisor.Decide(ctx, providersession.ApprovalDecision{Correlation: approval.Correlation, Decision: providersession.DecisionDeny})
		}
		return a.supervisor.Cancel(ctx, providersession.CancellationIntent{
			Session: turn.Session, Correlation: turn.Correlation, Reason: providersession.CancellationReasonUserRequested,
		})
	})
}

func dispatch(operation func() error) <-chan error {
	result := make(chan error, 1)
	go func() { result <- operation() }()
	return result
}
