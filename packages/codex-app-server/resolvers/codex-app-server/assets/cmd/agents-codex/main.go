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
	providerName = "codex"
	idleDeadline = 4 * time.Second
)

type setupResult struct {
	turn      appserversupervisor.LifecycleReference
	attempted bool
	err       error
}

type adapter struct {
	supervisor *appserversupervisor.Supervisor
	policy     appserversupervisor.LifecyclePolicy
	output     *outputStream
	claim      idleClaim
	state      string
	thread     string
	model      string
	reasoning  string
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	output := &outputStream{encoder: json.NewEncoder(os.Stdout)}
	output.write(run(ctx, os.Stdin, output))
}

func run(ctx context.Context, input io.Reader, output *outputStream) outputMessage {
	scanner := newScanner(input)
	if !scanner.Scan() {
		return terminal("failure", "A start request is required.")
	}
	request, err := decodeMessage(scanner.Bytes())
	if err != nil || request.Version != 1 || request.Operation != "start" || !validText(request.Prompt) ||
		(request.Model != "" && !identifier.MatchString(request.Model)) ||
		!slices.Contains([]string{"", "low", "medium", "high", "xhigh"}, request.Reasoning) ||
		(request.Thread != "" && !identifier.MatchString(request.Thread)) {
		return terminal("failure", "Invalid Codex start request.")
	}

	workspace, err := os.Getwd()
	if err != nil {
		return terminal("failure", "Could not determine the current workspace.")
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return terminal("failure", "Could not resolve the current workspace.")
	}
	codex, err := exec.LookPath("codex")
	if err != nil {
		return terminal("failure", "The Codex CLI was not found on PATH.")
	}
	codex, err = filepath.Abs(codex)
	if err != nil {
		return terminal("failure", "Could not resolve the Codex executable.")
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
			select {
			case controls <- message:
			case <-childCtx.Done():
				return
			}
		}
	}()
	return adapter.run(ctx, childCtx, request.Prompt, controls)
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
	claim := idleClaim{Evidence: "evidence-" + process, Model: model, Reasoning: appserversupervisor.PinnedReasoningEffort, ReadOnly: request.ReadOnly}
	session := providersession.SessionRef{Provider: providerName, SessionID: "session-" + process}
	if request.Thread != "" {
		claim, err = consumeIdle(claimPath(state, workspace, request.Thread), process)
		if err != nil {
			return nil, errors.New("This thread has no verified idle state for the requested workspace and policy.")
		}
		if (request.Model != "" && request.Model != claim.Model) || (request.Reasoning != "" && request.Reasoning != claim.Reasoning) || request.ReadOnly != claim.ReadOnly {
			_ = publishIdle(claimPath(state, workspace, request.Thread), claim)
			return nil, errors.New("This thread has no verified idle state for the requested workspace and policy.")
		}
		session.SessionID = request.Thread
	}
	policy, err := appserversupervisor.AgentLifecyclePolicy(workspace, claim.Model, claim.Reasoning, claim.ReadOnly)
	if err != nil {
		return nil, errors.New("The requested Codex workspace or model policy is invalid.")
	}
	deadlines := appserversupervisor.Deadlines{Startup: 15 * time.Second, Request: 90 * time.Second, Liveness: 3 * time.Minute, Shutdown: 1500 * time.Millisecond, Kill: 2 * time.Second}
	initialization := appserversupervisor.InitializationConfig{
		SchemaVersion: "v2", RequiredCapabilities: []string{"stableV2"}, ClientName: "dockpipe-agents", ClientVersion: "0.1.0",
		Model: appserversupervisor.PinnedModel, ReasoningEffort: appserversupervisor.PinnedReasoningEffort, StableWire: true,
	}
	identity := appserversupervisor.DurableIdentity{RecoveryEvidence: claim.Evidence, ProcessIncarnationID: "process-" + process, ConnectionID: "connection-" + process}
	launcher := appserversupervisor.HostLauncher{Executable: codex, Args: []string{"app-server", "--stdio"}, ReadOnly: claim.ReadOnly, StableWire: true}
	snapshots := appserversupervisor.FileSnapshotStore{Root: filepath.Join(state, "snapshots")}
	audit := appserversupervisor.FileAuditStore{Root: filepath.Join(state, "audit")}
	supervisor, err := appserversupervisor.NewWithStoresAndIdentity(session, launcher, deadlines, initialization, snapshots, audit, identity)
	if err != nil || supervisor.SetActivitySink(output.activity) != nil {
		return nil, errors.New("Could not construct the Codex supervisor.")
	}
	return &adapter{supervisor: supervisor, policy: policy, output: output, claim: claim, state: state, thread: request.Thread, model: request.Model, reasoning: request.Reasoning}, nil
}

func (a *adapter) setup(ctx context.Context, prompt string) setupResult {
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
	turn, err := a.supervisor.StartPromptTurn(ctx, thread, a.policy, prompt)
	if turn.Session.SessionID == "" {
		turn.Session = thread.Session
	}
	return setupResult{turn: turn, attempted: true, err: err}
}

func (a *adapter) run(ctx, childCtx context.Context, prompt string, controls <-chan inputMessage) outputMessage {
	setupCtx, stopSetup := context.WithCancel(childCtx)
	defer stopSetup()
	setup := make(chan setupResult, 1)
	go func() { setup <- a.setup(setupCtx, prompt) }()

	var active setupResult
	var approval *providersession.ApprovalRequest
	var pending <-chan error
	var completed outputMessage
	var knownIdle bool
	var cancelRequested bool
	var cancelling bool
	var deferred *inputMessage
	var idleTimer *time.Timer
	var idleExpiry <-chan time.Time
	defer func() {
		if idleTimer != nil {
			idleTimer.Stop()
		}
	}()
	signals := ctx.Done()

	for completed.Type == "" || setup != nil || (!knownIdle && idleExpiry != nil) {
		if cancelRequested && !cancelling && setup == nil && pending == nil && completed.Type == "" {
			cancelling = true
			pending = a.cancel(childCtx, active.turn, approval)
			approval = nil
		}
		select {
		case <-signals:
			signals = nil
			cancelRequested = true
			if setup != nil {
				stopSetup()
			}
		case result := <-setup:
			setup = nil
			active = result
			if result.err == nil && deferred != nil && !cancelRequested && completed.Type == "" {
				pending = a.control(childCtx, result.turn, *deferred, approval)
				if pending != nil && deferred.Operation == "decision" {
					approval = nil
				}
			}
			if result.err != nil && completed.Type == "" {
				switch {
				case result.attempted:
					completed = terminal("unknown", "The turn outcome could not be confirmed.")
				case cancelRequested:
					completed = terminal("cancelled", "")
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
				if setup != nil {
					stopSetup()
				}
				continue
			}
			if setup != nil && deferred == nil {
				deferred = &message
			}
			if setup == nil && completed.Type == "" && pending == nil && !cancelRequested {
				pending = a.control(childCtx, active.turn, message, approval)
				if pending != nil && message.Operation == "decision" {
					approval = nil
				}
			}
		case <-pending:
			pending = nil
		case event := <-a.supervisor.Events():
			switch {
			case event.Kind == providersession.EventApprovalRequested:
				approval = event.Approval
				details := a.supervisor.ApprovalPresentation(approval.Correlation)
				if details == "" {
					correlation := approval.Correlation
					pending = dispatch(func() error {
						return a.supervisor.Decide(childCtx, providersession.ApprovalDecision{Correlation: correlation, Decision: providersession.DecisionDeny})
					})
					approval = nil
				} else {
					a.output.write(outputMessage{Type: "approval", ID: approval.Correlation.DecisionID, Text: details})
				}
			case event.Kind == providersession.EventUserInputRequested:
				stopSetup()
				completed = terminal("unknown", "Codex requested interactive input outside this adapter's control contract.")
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
				if completed.Type == "" && setup == nil {
					if event.Summary == string(appserversupervisor.DisconnectApprovalDenied) {
						completed = terminal("failure", "The requested approval was declined.")
					} else {
						completed = terminal("unknown", "Codex disconnected before confirming the turn outcome.")
					}
				}
			}
		case <-idleExpiry:
			idleExpiry = nil
		}
	}

	shutdownCtx, stopShutdown := context.WithTimeout(context.Background(), 5*time.Second)
	defer stopShutdown()
	if err := a.supervisor.Shutdown(shutdownCtx); err == nil && knownIdle {
		path := claimPath(a.state, a.policy.Workspace, active.turn.Session.SessionID)
		if err := publishIdle(path, a.claim); err != nil && completed.Text == "" {
			completed.Text = "The turn completed, but continuation state could not be saved."
		}
	}
	return completed
}

func (a *adapter) control(ctx context.Context, turn appserversupervisor.LifecycleReference, message inputMessage, approval *providersession.ApprovalRequest) <-chan error {
	switch message.Operation {
	case "steer":
		if validText(message.Text) && a.supervisor.State() == providersession.StateRunning {
			return dispatch(func() error { return a.supervisor.SteerPromptTurn(ctx, turn, a.policy, message.Text) })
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
