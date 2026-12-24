package main

import (
	"context"
	"encoding/json"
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
	hostStopDeadline        = 5 * time.Second
	stopCleanupReserve      = time.Second
	dispatchStopDeadline    = 3 * time.Second
)

type setupResult struct {
	turn      appserversupervisor.LifecycleReference
	attempted bool
	err       error
	claim     *dispatchClaim
}

type turnPrompt struct {
	schema         string
	fileReferences []string
	skillIDs       []string
	review         *appserversupervisor.ReviewTarget
	text           string
	images         appserversupervisor.InlineImages
}

type adapter struct {
	compact         bool
	review          bool
	questionForms   bool
	start           promptDispatch
	supervisor      *appserversupervisor.Supervisor
	policy          appserversupervisor.LifecyclePolicy
	output          *outputStream
	claim           idleClaim
	reservation     *idleReservation
	forkReservation *idleReservation
	forkReleaseErr  error
	forkPoint       string
	forkParent      string
	forkAttempt     string
	state           string
	thread          string
	model           string
	reasoning       string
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
	request, action, err := decodeInitialFrame(line)
	if err != nil {
		return terminal("failure", "Invalid Codex adapter request.")
	}
	if request.RateLimitAlert && (request.Operation != "start" || request.hasSkills() || request.Review != nil || request.ForkThread != nil) {
		return terminal("failure", "Rate limit alerts require an ordinary prompt.")
	}
	var prompt turnPrompt
	if request.FileReference != nil || request.FileReferences != nil {
		prompt.fileReferences, err = request.selectedFiles(line)
		if err != nil {
			return terminal("failure", "Invalid Codex file reference.")
		}
	}
	var inspectionRequest appserversupervisor.InspectionRequest
	var inspectionCursor string
	switch request.Operation {
	case "recover_fork":
		// Closed local recovery frame was validated before any provider work.
	case "thread_action", "skill_setting", "compact", "goal_change":
		// Validated separately above.
	case "start":
		if (request.ForkAttempt != nil || request.ForkPoint != nil) && request.ForkThread == nil {
			return terminal("failure", "A fork attempt requires its native parent.")
		}
		if request.ForkThread != nil && request.Review == nil {
			if _, err := request.forkParent(line); err != nil {
				return terminal("failure", "Invalid Codex fork request.")
			}
		}
		if request.Answers != nil || (request.QuestionForms && request.ReadOnly) ||
			request.Section != "" || request.Choice != nil || request.Search != nil || request.Cursor != nil || !validText(request.Prompt) ||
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
		prompt.text = request.Prompt
		prompt.schema = request.schema
		prompt.images = images
		if request.hasSkills() {
			prompt.skillIDs, err = request.selectedSkills(line)
			if err != nil {
				return terminal("failure", "Invalid Codex skill selection.")
			}
		}
		if request.Review != nil {
			target, err := decodeReview(line, request)
			if err != nil {
				return terminal("failure", "Invalid read-only Codex review request.")
			}
			prompt.review = &target
		}
		request.Image = nil
		request.Images = nil
	case "inspect":
		if request.ForkPoint != nil || request.ForkAttempt != nil || request.ForkThread != nil || request.hasSkills() || request.Review != nil || request.Answers != nil || request.QuestionForms || request.Prompt != "" || request.Model != "" ||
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
	if request.Operation == "recover_fork" {
		return recoverFork(ctx, workspace, request)
	}
	if !reviewWorkspaceAvailable(workspace, prompt.review) {
		return terminal("failure", "Open a Git checkout to review a branch or commit.")
	}
	codex, err := codexExecutable()
	if err != nil {
		return terminal("failure", err.Error())
	}
	if request.Operation == "goal_change" {
		return applyGoalChange(ctx, scanner, workspace, codex, *request.goalChange)
	}
	if request.Operation == "skill_setting" {
		return applySkillSetting(ctx, scanner, workspace, codex, *request.skillSetting)
	}
	if request.Operation == "thread_action" {
		return applyThreadAction(ctx, scanner, workspace, codex, action)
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
			if message.Operation == "steer_images" {
				if !message.validImageSteer(scanner.Bytes()) {
					continue
				}
			} else if message.invalidControlPayload() {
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
	if os.Getenv("DOCKPIPE_AGENTS_CODEX_LOCAL_ONLY") == "1" {
		return "", errors.New("The Codex CLI was not found on PATH.")
	}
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
	forkPoint, err := request.forkPointID()
	if err != nil {
		return nil, err
	}
	forkAttempt, err := request.forkAttemptID()
	if err != nil {
		return nil, err
	}
	var reservation *idleReservation
	var forkReservation *idleReservation
	var forkParent string
	session := providersession.SessionRef{Provider: providerName, SessionID: "session-" + process}
	if request.Thread != "" {
		reservation, err = reserveIdle(claimPath(state, workspace, request.Thread), process, request)
		if err != nil {
			return nil, errors.New("Codex did not send this request. It could not verify the idle thread for this workspace and policy. Check the original thread before starting a new chat.")
		}
		claim = reservation.claim
		claim.Directory = process
		session.SessionID = request.Thread
	}
	if request.ForkThread != nil {
		forkParent, err = request.forkParentID()
		if err != nil || request.Thread != "" {
			return nil, errors.Join(errors.New("Invalid Codex fork parent."), reservation.finish(true))
		}
		forkReservation, err = reserveIdle(claimPath(state, workspace, forkParent), process, request)
		if err != nil {
			return nil, errors.New("This fork parent has no verified idle state for the requested workspace and policy.")
		}
		claim.Model = forkReservation.claim.Model
		claim.Reasoning = forkReservation.claim.Reasoning
	}
	policy, err := appserversupervisor.AgentLifecyclePolicy(workspace, claim.Model, claim.Reasoning, claim.ReadOnly)
	if err != nil {
		return nil, errors.Join(errors.New("The requested Codex workspace or model policy is invalid."), finishReservations(reservation, forkReservation))
	}
	keepForkAttempt := false
	if forkAttempt != "" {
		claim.Directory, err = allocateForkAttempt(state, workspace, forkAttempt)
		if err != nil {
			return nil, errors.Join(errors.New("This Codex fork attempt cannot be reused."), finishReservations(reservation, forkReservation))
		}
		defer func() {
			if !keepForkAttempt {
				discardAttempt(state, claim.Directory)
			}
		}()
	}
	deadlines := appserversupervisor.Deadlines{Startup: 15 * time.Second, Request: providerRequestDeadline, Liveness: 3 * time.Minute, Shutdown: 1500 * time.Millisecond, Kill: 2 * time.Second}
	initialization := appserversupervisor.InitializationConfig{
		ManualCompaction: request.Operation == "compact",
		Review:           request.Review != nil,
		RateLimitAlert:   request.RateLimitAlert,
		ToolProgress:     true,
		GoalProgress:     !claim.ReadOnly && request.Review == nil && request.Operation != "compact",
		SchemaVersion:    "v2", RequiredCapabilities: []string{"stableV2"}, ClientName: "dockpipe-agents", ClientVersion: "0.1.0",
		Model: appserversupervisor.PinnedModel, ReasoningEffort: appserversupervisor.PinnedReasoningEffort, StableWire: true,
	}
	identity := appserversupervisor.DurableIdentity{RecoveryEvidence: claim.Evidence, ProcessIncarnationID: "process-" + process, ConnectionID: "connection-" + process}
	launcher := appserversupervisor.HostLauncher{Executable: codex, Args: []string{"app-server", "--stdio"}, ReadOnly: claim.ReadOnly, StableWire: true}
	if request.Review != nil && forkParent != "" {
		launcher, err = appserversupervisor.DetachedReviewLauncher(codex, policy)
		if err != nil {
			return nil, errors.Join(err, finishReservations(reservation, forkReservation))
		}
	}
	current := evidenceDirectory(state, claim.Directory)
	snapshots := stagedStore{current: appserversupervisor.FileSnapshotStore{Root: filepath.Join(current, "snapshots")}}
	audit := stagedStore{current: appserversupervisor.FileAuditStore{Root: filepath.Join(current, "audit")}}
	priorReservation := reservation
	if priorReservation == nil {
		priorReservation = forkReservation
	}
	if priorReservation != nil {
		prior := evidenceDirectory(state, priorReservation.claim.Directory)
		snapshots.prior = appserversupervisor.FileSnapshotStore{Root: filepath.Join(prior, "snapshots")}
		audit.prior = appserversupervisor.FileAuditStore{Root: filepath.Join(prior, "audit")}
	}
	supervisor, err := appserversupervisor.NewWithStoresAndIdentity(session, launcher, deadlines, initialization, snapshots, audit, identity)
	if err != nil || supervisor.SetActivitySink(output.activitySink(priorReservation == nil)) != nil {
		return nil, errors.Join(errors.New("Could not construct the Codex supervisor."), finishReservations(reservation, forkReservation))
	}
	if request.TerminalOutput {
		if err := supervisor.SetTerminalSink(output.terminal); err != nil {
			return nil, errors.Join(err, finishReservations(reservation, forkReservation))
		}
	}
	bridge := &adapter{
		compact:         initialization.ManualCompaction,
		review:          request.Review != nil,
		supervisor:      supervisor,
		policy:          policy,
		output:          output,
		claim:           claim,
		reservation:     reservation,
		forkReservation: forkReservation,
		forkParent:      forkParent,
		forkPoint:       forkPoint,
		forkAttempt:     forkAttempt,
		state:           state,
		thread:          request.Thread,
		model:           request.Model,
		reasoning:       request.Reasoning,
		questionForms:   request.QuestionForms,
	}
	if err := supervisor.SetTurnWrittenSink(bridge.announceThread); err != nil {
		return nil, errors.Join(err, finishReservations(reservation, forkReservation))
	}
	keepForkAttempt = true
	return bridge, nil
}

// The detached callback runs synchronously on setup after child validation.
// Agents can resume the parent as soon as the child frame reaches the host.
func (a *adapter) announceThread(threadID string) {
	if a.review && a.forkParent != "" {
		a.forkReleaseErr = a.releaseForkParent()
		if a.forkReleaseErr != nil {
			return
		}
	}
	a.output.write(outputMessage{Type: "thread", Thread: threadID})
}

func (a *adapter) setup(ctx context.Context, prompt turnPrompt) (result setupResult) {
	defer func() {
		result.err = errors.Join(result.err, a.forkReleaseErr, a.releaseForkParent())
	}()
	var thread appserversupervisor.LifecycleReference
	var reviewParent *providersession.RecoveryRequest
	var err error
	if a.thread == "" {
		if err := a.supervisor.Start(ctx); err != nil {
			return setupResult{err: err}
		}
		selectedModel, selectedReasoning := a.model, a.reasoning
		if a.forkParent != "" {
			selectedModel, selectedReasoning = a.claim.Model, a.claim.Reasoning
		}
		model, reasoning, selectionErr := a.supervisor.PreferredModelReasoning(ctx, selectedModel, selectedReasoning)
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
		if a.forkParent != "" {
			parent := providersession.RecoveryRequest{
				Session:          providersession.SessionRef{Provider: providerName, SessionID: a.forkParent},
				RecoveryEvidence: a.forkReservation.claim.Evidence,
			}
			if prompt.review != nil {
				// review/start creates the child itself. Hold the parent idle
				// reservation until setup returns with the correlated reply.
				reviewParent = &parent
			} else {
				thread, err = a.supervisor.ForkThreadAt(ctx, a.policy, parent, a.forkPoint)
				err = errors.Join(err, a.releaseForkParent())
				if err == nil && thread.Session.SessionID == a.forkParent {
					err = errors.New("Codex returned the parent as its fork child")
				}
			}
		} else {
			thread, err = a.supervisor.StartThreadForAttachments(ctx, a.policy, prompt.images)
		}
	} else {
		request := providersession.RecoveryRequest{
			Session: providersession.SessionRef{Provider: providerName, SessionID: a.thread}, RecoveryEvidence: a.claim.Evidence,
		}
		thread, _, err = a.supervisor.RecoverBaseline(ctx, request, a.policy)
	}
	if err != nil {
		return setupResult{err: err}
	}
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
	beforeWrite := func() error {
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
	}
	var turn appserversupervisor.LifecycleReference
	if a.compact {
		turn, err = a.supervisor.StartCompactionWithClaim(ctx, thread, a.policy, beforeWrite)
	} else if reviewParent != nil {
		turn, err = a.supervisor.StartDetachedReviewWithClaim(ctx, *reviewParent, a.policy, *prompt.review, beforeWrite)
	} else if prompt.review != nil {
		turn, err = a.supervisor.StartReviewWithClaim(ctx, thread, a.policy, *prompt.review, beforeWrite)
	} else if prompt.schema != "" {
		turn, err = a.supervisor.StartStructuredPromptWithClaim(ctx, thread, a.policy, prompt.text, prompt.schema, beforeWrite)
	} else if len(prompt.fileReferences) > 0 {
		turn, err = a.supervisor.StartFileReferencesTurnWithClaim(ctx, thread, a.policy, prompt.text, prompt.fileReferences, beforeWrite)
	} else if len(prompt.skillIDs) > 0 {
		turn, err = a.supervisor.StartSkillsTurnWithClaim(ctx, thread, a.policy, prompt.text, prompt.skillIDs, beforeWrite)
	} else {
		turn, err = a.supervisor.StartPromptImagesTurnWithClaim(ctx, thread, a.policy, prompt.text, prompt.images, beforeWrite)
	}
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
	var automaticDenialReason string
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
	var stopTimer *time.Timer
	var stopExpiry <-chan time.Time
	var shutdownDeadline time.Time
	defer func() {
		if idleTimer != nil {
			idleTimer.Stop()
		}
		if stopTimer != nil {
			stopTimer.Stop()
		}
	}()
	requestStop := func(waitingForAnswer bool) {
		if cancelRequested {
			return
		}
		cancelRequested = true
		currentQuestion = nil
		// One absolute deadline covers setup, decisions, steering, interrupt
		// delivery and terminal confirmation. A second Stop cannot extend it.
		shutdownDeadline = time.Now().Add(hostStopDeadline)
		stopTimer = time.NewTimer(time.Until(shutdownDeadline) - stopCleanupReserve)
		stopExpiry = stopTimer.C
		if setup != nil && !waitingForAnswer {
			a.start.requestStop(stopSetup)
		}
	}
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
	finishDecision := func(err error) {
		decision = nil
		if pendingDecision != "" && err == nil {
			a.output.write(outputMessage{Type: "decision_received", ID: pendingDecision})
		}
		pendingDecision = ""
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
			if a.compact || prompt.review != nil || cancelRequested || details == "" || !slices.Contains(approval.AllowedDecisions, providersession.DecisionApprove) {
				automaticDenial = approval
				approval = nil
			} else {
				a.output.write(outputMessage{
					Type:           "approval",
					ID:             approval.Correlation.DecisionID,
					ApprovalKind:   approval.Reason,
					DenialEndsTurn: true,
					Text:           details,
				})
			}
		case event.Kind == providersession.EventUserInputRequested:
			if cancelRequested || completed.Type != "" {
				return
			}
			if a.compact || prompt.review != nil {
				requestStop(false)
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
		case event.Summary == "thread_idle":
			if completed.Type != "" {
				knownIdle = true
			}
		case event.Summary == "turn_completed" || event.Summary == "turn_failed" || event.Summary == "turn_interrupted" || event.State == providersession.StateCancelled:
			switch event.Summary {
			case "turn_completed":
				if a.compact {
					completed = terminal("success", "Context compacted.")
					break
				}
				var text string
				if prompt.review != nil {
					var confirmed bool
					text, confirmed = a.supervisor.CompletedTurnTextFor(event.Correlation)
					if !confirmed || !validText(text) {
						completed = terminal("failure", "Codex did not provide a confirmed review result.")
						break
					}
				} else {
					text, _ = a.supervisor.CompletedTurnText()
				}
				a.output.completeText(text)
				completed = terminal("success", "")
			case "turn_failed":
				if a.compact {
					completed = terminal("failure", "Codex could not compact this conversation.")
				} else if prompt.review != nil {
					completed = terminal("failure", "Codex could not complete the review.")
				} else {
					completed = terminal("failure", "Codex reported a failed turn.")
				}
			default:
				completed = terminal("cancelled", "")
			}
			idleTimer = time.NewTimer(idleDeadline)
			idleExpiry = idleTimer.C
		case event.State == providersession.StateDisconnected:
			idleExpiry = nil
			disconnect = event.Summary
			if completed.Type == "" && setup == nil {
				completed = a.disconnectedTurn(disconnect, cancelRequested, automaticDenialReason)
			}
		}
	}

	for completed.Type == "" || setup != nil || pendingDecision != "" || answer != nil || (!knownIdle && idleExpiry != nil) {
		waitingForAnswerHandoff := answerHandoffPending()
		if automaticDenial != nil && decision == nil && completed.Type == "" {
			correlation := automaticDenial.Correlation
			automaticDenialReason = automaticDenial.Reason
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
		if cancelRequested && !waitingForAnswerHandoff && completed.Type == "" && (pendingOperation == "steer" || pendingOperation == "steer_images") {
			// The supervisor orders the interrupt after the steer write.
			// dispatch buffers the steer result, so a missing steer reply
			// cannot hold up the native interrupt or block its sender.
			pending = nil
			pendingOperation = ""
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
			requestStop(waitingForAnswerHandoff)
		case result := <-setup:
			a.start.finish()
			setup = nil
			active = result
			if result.err == nil && disconnect != "" && completed.Type == "" {
				completed = a.disconnectedTurn(disconnect, cancelRequested, automaticDenialReason)
			}
			if result.err == nil && deferred != nil && !cancelRequested && completed.Type == "" && pending == nil {
				pending = a.control(childCtx, result.turn, *deferred, approval)
				if pending != nil {
					pendingOperation = deferred.Operation
				}
			}
			if result.err != nil && completed.Type == "" {
				switch {
				case result.attempted && a.supervisor.ModelRerouted():
					completed = disconnectedTurn(string(appserversupervisor.DisconnectModelRerouted), cancelRequested, automaticDenialReason)
				case result.attempted:
					completed = terminal("unknown", "The turn outcome could not be confirmed.")
				case cancelRequested:
					completed = terminal("cancelled", "")
				case errors.Is(result.err, appserversupervisor.ErrReadOnlyVersion):
					completed = terminal("failure", appserversupervisor.ErrReadOnlyVersion.Error())
				case errors.Is(result.err, appserversupervisor.ErrFileReferenceUnavailable):
					completed = terminal("failure", "The selected file reference could not be verified. Select the file again.")
				case errors.Is(result.err, appserversupervisor.ErrSkillUnavailable):
					completed = terminal("failure", "The selected Codex skill could not be verified. Refresh the skill list before sending.")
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
				requestStop(waitingForAnswerHandoff)
				continue
			}
			if a.compact || prompt.review != nil {
				// A reviewed scope cannot be changed mid-turn.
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
			steering := message.Operation == "steer" || message.Operation == "steer_images"
			if steering && !cancelRequested && completed.Type == "" &&
				(pending != nil || (setup != nil && deferred != nil)) {
				notice := "Text steering rejected. Another instruction is pending."
				if message.Operation == "steer_images" {
					notice = "Image steering rejected. Another instruction is pending."
				}
				a.output.write(outputMessage{Type: "tool", Text: notice})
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
			if errors.Is(err, appserversupervisor.ErrSteerRejected) && !cancelRequested {
				notice := "Codex rejected the steering instruction."
				if pendingOperation == "steer_images" {
					notice = "Image steering rejected. Codex declined the instruction."
				}
				a.output.write(outputMessage{Type: "tool", Text: notice})
			} else if pendingOperation == "steer_images" && err != nil && !cancelRequested {
				notice := "Image steering delivery could not be confirmed."
				if errors.Is(err, appserversupervisor.ErrImageModelUnsupported) {
					notice = "Image steering rejected. The selected model does not advertise image input."
				} else if errors.Is(err, appserversupervisor.ErrInvalidInlineImage) {
					notice = "Image steering rejected. Check the image format and limits."
				}
				a.output.write(outputMessage{Type: "tool", Text: notice})
			}
			if pendingOperation == "cancel" && errors.Is(err, appserversupervisor.ErrCancellationApprovalPending) {
				cancelling = false
				awaitingCancelApproval = approval == nil && automaticDenial == nil
			}
			pending = nil
			pendingOperation = ""
		case err := <-decision:
			finishDecision(err)
		case err := <-answer:
			finishAnswerDelivery(err)
		case event := <-events:
			handleEvent(event)
		case <-idleExpiry:
			idleExpiry = nil
		case <-stopExpiry:
			stopExpiry = nil
			// The select may have picked the timer over an already queued
			// terminal event. Include its matching idle event and receipts.
			drainStopHandoff(events, handleEvent, answer, finishAnswerDelivery)
			select {
			case err := <-decision:
				if err == nil {
					finishDecision(err)
				}
			default:
			}
			if setup != nil {
				stopSetup()
				return a.finishStoppedSetup(setup, completed, knownIdle, shutdownDeadline)
			}
			if completed.Type == "" {
				switch {
				case awaitingAnswerResolution.RequestID != "":
					completed = terminal("unknown", "Codex did not resolve the submitted answer before cancellation.")
				case answer != nil:
					completed = terminal("unknown", "Codex resolved the submitted answer. The local answer receipt could not be confirmed before cancellation.")
				case awaitingCancelApproval || pendingDecision != "":
					completed = terminal("unknown", "Codex did not confirm the approval response before cancellation.")
				default:
					completed = terminal("unknown", "Codex did not confirm interruption before the Stop deadline.")
				}
			}
			pendingDecision = ""
			answer = nil
			idleExpiry = nil
		}
	}

	return a.finishBy(active, completed, knownIdle, shutdownDeadline)
}

func drainStopHandoff(events <-chan providersession.Event,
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

func (a *adapter) disconnectedTurn(reason string, cancelRequested bool, automaticDenialReason string) outputMessage {
	result := disconnectedTurn(reason, cancelRequested, automaticDenialReason)
	if reason == string(appserversupervisor.DisconnectEventOrdering) && a.supervisor != nil {
		if detail := a.supervisor.OrderingContext(); detail != "" {
			result.Text += " Event categories: " + detail + "."
		}
	}
	return result
}

func disconnectedTurn(reason string, cancelRequested bool, automaticDenialReason string) outputMessage {
	switch appserversupervisor.DisconnectReason(reason) {
	case appserversupervisor.DisconnectEventOrdering:
		return terminal("unknown", "Agents received Codex updates in an unsupported event order and disconnected before confirming the turn outcome. Check the original thread and workspace before retrying.")
	case appserversupervisor.DisconnectModelRerouted:
		return terminal("unknown", "Codex reported a model routing change. The turn outcome is unknown. Check the original thread and workspace before retrying.")
	case appserversupervisor.DisconnectAccountNotice:
		return terminal("unknown", "Codex sent an account notice. The turn outcome is unknown. Check Provider catalog → Account and the original thread before retrying.")
	case appserversupervisor.DisconnectNativeDelegation:
		return terminal("unknown", "Codex reported native subagent activity. The resolver disconnected because native delegation is disabled. "+
			"The turn outcome is unknown. Check the original thread and workspace before retrying. Review each worker’s task and access separately.")
	case appserversupervisor.DisconnectThreadClosed:
		return terminal("unknown", "Codex reported that this thread closed. The turn outcome is unknown. Check the original thread before retrying.")
	case appserversupervisor.DisconnectThreadDeleted:
		return terminal("unknown", "Codex reported that this thread was deleted. The turn outcome is unknown. Check workspace changes before starting a new chat.")
	}
	if reason == string(appserversupervisor.DisconnectApprovalDenied) && !cancelRequested {
		switch automaticDenialReason {
		case providersession.ApprovalReasonPermission:
			return terminal("failure", "Agents automatically declined a request for additional permissions. No permissions were granted.")
		case providersession.ApprovalReasonWorkspaceChange:
			return terminal("failure", "Agents automatically declined a workspace change because it could not offer a one-time review.")
		case providersession.ApprovalReasonCommandExecution:
			return terminal("failure", "Agents automatically declined a command because it could not offer a one-time review.")
		default:
			return terminal("failure", "The requested approval was declined.")
		}
	}
	return terminal("unknown", "Codex disconnected before confirming the turn outcome.")
}

func (a *adapter) finish(active setupResult, completed outputMessage, knownIdle bool) outputMessage {
	return a.finishBy(active, completed, knownIdle, time.Time{})
}

func (a *adapter) finishBy(active setupResult, completed outputMessage, knownIdle bool, deadline time.Time) outputMessage {
	if deadline.IsZero() {
		deadline = time.Now().Add(hostStopDeadline)
	}
	shutdownCtx, stopShutdown := context.WithDeadline(context.Background(), deadline)
	defer stopShutdown()
	shutdownErr := a.supervisor.Shutdown(shutdownCtx)
	record := a.supervisor.ShutdownRecord()
	completed.unconfirmedShutdown = !errors.Is(shutdownErr, appserversupervisor.ErrNotStarted) &&
		(shutdownErr != nil || (record.ExitedAt.IsZero() && !record.NoChild))
	canClean := !completed.unconfirmedShutdown &&
		(errors.Is(shutdownErr, appserversupervisor.ErrNotStarted) || a.supervisor.WaitDisconnect(shutdownCtx) == nil)
	reservationErr, finalized := active.claim.finish(shutdownCtx, func() error {
		return a.finalizeContinuation(active, completed, knownIdle, canClean, shutdownErr, func() error {
			return a.supervisor.VerifyIdleContinuation(shutdownCtx)
		})
	})
	if !finalized {
		return continuationLost(completed)
	}
	if errors.Is(reservationErr, errPredecessorCleanup) {
		// The next reservation retries retirement before it can dispatch.
		completed = withContinuationNotice(completed, "Codex continuation saved. Previous session cleanup is pending.")
	} else if reservationErr != nil {
		return continuationLost(completed)
	}
	// The early thread event is provisional. Confirm the exact compaction, review or fork
	// binding only after the verified successor has been published.
	if (a.compact || a.review || a.forkParent != "") && active.attempted && completed.Status == "success" {
		completed.Thread = active.turn.Session.SessionID
	}
	return completed
}

func (a *adapter) finalizeContinuation(active setupResult,
	completed outputMessage,
	knownIdle, canClean bool,
	shutdownErr error,
	verifyIdle func() error,
) error {
	if !active.attempted {
		if canClean {
			discardAttempt(a.state, a.claim.Directory)
		}
		return a.reservation.finish(true)
	}
	retireUnrecoverable := func() error {
		if canClean {
			discardAttempt(a.state, a.claim.Directory)
			if a.reservation != nil && a.reservation.phase == claimConsumed {
				discardAttempt(a.state, a.reservation.claim.Directory)
			}
		}
		return a.reservation.finish(false)
	}
	if completed.Status == "unknown" || active.turn.Session.SessionID == "" {
		return retireUnrecoverable()
	}
	if shutdownErr != nil || !canClean || !knownIdle || verifyIdle() != nil {
		return errors.Join(errors.New("Codex continuation could not be verified"), retireUnrecoverable())
	}
	// Verification authorizes publication while this worker holds the lock.
	// The caller's wait can expire independently. A failed stage leaves both
	// evidence sets and the consumed anchor intact.
	path := claimPath(a.state, a.policy.Workspace, active.turn.Session.SessionID)
	var err error
	if a.forkAttempt != "" && completed.Status == "success" {
		_, err = publishSuccessorPrepared(path, a.claim, a.reservation, func(claim idleClaim) error {
			return a.prepareForkProof(active.turn.Session.SessionID, claim)
		})
	} else {
		_, err = publishSuccessor(path, a.claim, a.reservation)
	}
	if a.reservation != nil {
		err = errors.Join(err, a.reservation.lock.Close())
	}
	return err
}

func continuationLost(completed outputMessage) outputMessage {
	return withContinuationNotice(completed, "Codex continuation could not be saved.")
}

func withContinuationNotice(completed outputMessage, notice string) outputMessage {
	if completed.Text != "" {
		completed.Text += " "
	}
	completed.Text += notice
	return completed
}

func (a *adapter) control(ctx context.Context, turn appserversupervisor.LifecycleReference, message inputMessage, approval *providersession.ApprovalRequest) <-chan error {
	if (message.Operation == "steer" || message.Operation == "steer_images") && a.supervisor.State() != providersession.StateRunning {
		notice := "Text steering rejected. The turn is not accepting instructions."
		if message.Operation == "steer_images" {
			notice = "Image steering rejected. The turn is not accepting instructions."
		}
		a.output.write(outputMessage{Type: "tool", Text: notice})
		return nil
	}
	switch message.Operation {
	case "steer_images":
		if message.Text == nil {
			return nil
		}
		return dispatch(func() error {
			var urls []string
			if json.Unmarshal(message.Images, &urls) != nil {
				return appserversupervisor.ErrInvalidInlineImage
			}
			images, err := appserversupervisor.ParseInlineImages(urls)
			if err != nil {
				return err
			}
			return a.supervisor.SteerPromptImagesTurn(ctx, turn, a.policy, *message.Text, images)
		})
	case "steer":
		if message.Text != nil && validText(*message.Text) {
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
