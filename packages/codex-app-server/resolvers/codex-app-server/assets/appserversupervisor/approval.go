package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

// CAS-07 keeps App Server request shapes private. It projects only a small
// neutral subset and never persists command text, patches, prompts, messages,
// provider request IDs, permission payloads, answers, or private mappings.
var (
	ErrDecisionUnavailable          = errors.New("app server approval decision is unavailable")
	ErrDecisionRejected             = errors.New("app server approval decision was rejected")
	ErrUserInputPromptUnavailable   = errors.New("app server user-input prompt is unavailable")
	ErrUserInputPromptRejected      = errors.New("app server user-input prompt was rejected")
	ErrUserInputResponseUnavailable = errors.New("app server user-input response is unavailable")
	ErrUserInputResponseRejected    = errors.New("app server user-input response was rejected")
)

type pendingKind uint8

const (
	pendingCommand pendingKind = iota + 1
	pendingFileChange
	pendingPermission
	pendingUserInput
)

type pendingRequest struct {
	presentation     string
	nativeDenial     string
	providerID       uint64
	kind             pendingKind
	correlation      providersession.Correlation
	approval         *providersession.ApprovalRequest
	prompt           *providersession.UserInputPrompt
	input            []pendingUserInputQuestion
	decisionInFlight bool
	denialDone       chan struct{}
	expired          bool
	expiresAt        time.Time
	cancelResponse   context.CancelFunc
	timer            *time.Timer
}

type pendingUserInputQuestion struct {
	mcpChoice      bool
	questionID     string
	answerByOption map[string]string
}

type providerUserInputQuestion struct {
	id         string
	header     string
	summary    string
	options    []providerUserInputOption
	allowOther bool
}

type providerUserInputOption struct {
	answer      string
	label       string
	description string
}

type serverRequestParams struct {
	ThreadID                     string            `json:"threadId"`
	TurnID                       string            `json:"turnId"`
	ItemID                       string            `json:"itemId"`
	Command                      string            `json:"command"`
	EnvironmentID                string            `json:"environmentId"`
	Cwd                          string            `json:"cwd"`
	Patch                        string            `json:"patch"`
	AvailableDecisions           json.RawMessage   `json:"availableDecisions"`
	GrantRoot                    string            `json:"grantRoot"`
	AdditionalPermissions        json.RawMessage   `json:"additionalPermissions"`
	NetworkApprovalContext       json.RawMessage   `json:"networkApprovalContext"`
	ProposedExecpolicyAmendment  json.RawMessage   `json:"proposedExecpolicyAmendment"`
	ProposedNetworkPolicyChanges json.RawMessage   `json:"proposedNetworkPolicyAmendments"`
	Permissions                  json.RawMessage   `json:"permissions"`
	Questions                    []json.RawMessage `json:"questions"`
}

func (s *Supervisor) handleServerRequest(providerID uint64, method string, raw json.RawMessage) DisconnectReason {
	if len(raw) == 0 || !json.Valid(raw) {
		return DisconnectMalformedEnvelope
	}
	var params serverRequestParams
	if json.Unmarshal(raw, &params) != nil {
		return DisconnectMalformedEnvelope
	}
	if method != mcpChoiceRequest && !serverRequestShapeAllowed(method, raw) {
		return DisconnectUnsupportedEvent
	}
	if s.initialization.StableWire && method == "item/commandExecution/requestApproval" && optionalPolicySuggestion(params) {
		// Ignore only the optional persistent alternative. The exact
		// command still requires its own single-use approval.
		params.ProposedExecpolicyAmendment = nil
	}
	kind, approvalReason, allowedDecisions, reason := classifyServerRequest(method, params)
	if reason != "" {
		return reason
	}
	nativeDenial := "decline"
	if kind == pendingCommand {
		var ok bool
		allowedDecisions, nativeDenial, ok = commandApprovalDecisions(params.AvailableDecisions)
		if !ok {
			return DisconnectUnsupportedEvent
		}
	}
	var inputQuestions []providerUserInputQuestion
	var mcpServer string
	if method == mcpChoiceRequest {
		question, server, ok := parseMCPChoice(raw)
		if !s.initialization.StableWire || !ok {
			return DisconnectUnsupportedEvent
		}
		mcpServer = server
		inputQuestions = []providerUserInputQuestion{question}
	} else if kind == pendingUserInput {
		var ok bool
		inputQuestions, ok = parseProviderUserInputQuestions(params.Questions, s.initialization.StableWire)
		if !ok {
			return DisconnectUnsupportedEvent
		}
	}

	s.mu.Lock()
	if s.lifecycle.readOnly {
		s.mu.Unlock()
		return DisconnectUnsupportedCapability
	}
	if !s.started || !s.initialized || !s.lifecycle.active {
		s.lastNotification = "approval_inactive"
		s.mu.Unlock()
		return DisconnectEventOrdering
	}
	if method == mcpChoiceRequest {
		if s.lifecycle.itemType != "mcpToolCall" || s.lifecycle.mcpServer != mcpServer || s.lifecycle.mcpTool == "" {
			s.mu.Unlock()
			return DisconnectCorrelationMismatch
		}
		params.ItemID = s.lifecycle.itemID
		question := &inputQuestions[0]
		fieldLabel := " · Field "
		if strings.Contains(question.id, ", ") {
			fieldLabel = " · Fields "
		}
		question.summary = "MCP server " + mcpServer + " · Tool " + s.lifecycle.mcpTool +
			fieldLabel + question.id + ". Sending a value shares it with this server. Server message: " + question.summary
	}
	if !validID(params.ThreadID) || !validID(params.TurnID) || !validID(params.ItemID) {
		s.mu.Unlock()
		return DisconnectMalformedEnvelope
	}
	// Native user-input and permission tools send their request with a call ID
	// without a separate item/started notification.
	standaloneRequest := s.initialization.StableWire && (kind == pendingUserInput || kind == pendingPermission) && s.lifecycle.itemID == ""
	if params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID ||
		(!standaloneRequest && params.ItemID != s.lifecycle.itemID) {
		if params.ThreadID != s.lifecycle.threadID || params.TurnID != s.lifecycle.turnID {
			s.lastNotification = "approval_turn_mismatch"
		} else {
			s.lastNotification = "approval_item_mismatch"
		}
		s.mu.Unlock()
		return DisconnectCorrelationMismatch
	}
	if s.state != providersession.StateRunning || s.lifecycle.pending != nil {
		s.lastNotification = "approval_not_running"
		s.mu.Unlock()
		return DisconnectEventOrdering
	}
	s.lifecycle.requestCounter++
	requestRef := "request-" + strconv.FormatUint(s.lifecycle.requestCounter, 10)
	decisionRef := "decision-" + strconv.FormatUint(s.lifecycle.requestCounter, 10)
	correlation := s.eventCorrelation(s.lifecycle.turnID, params.ItemID)
	correlation.RequestID, correlation.DecisionID = requestRef, decisionRef
	pending := &pendingRequest{providerID: providerID, kind: kind, correlation: correlation, nativeDenial: nativeDenial}
	if s.initialization.StableWire {
		pending.presentation = s.approvalPresentationLocked(kind, params)
	}
	if kind == pendingUserInput {
		request := providersession.UserInputRequest{Correlation: correlation, PromptRef: requestRef}
		prompt, input, ok := projectProviderUserInput(inputQuestions, request)
		if !ok {
			s.mu.Unlock()
			return DisconnectUnsupportedEvent
		}
		pending.prompt = &prompt
		input[0].mcpChoice = method == mcpChoiceRequest
		pending.input = input
	} else {
		approval := providersession.ApprovalRequest{
			Correlation:      correlation,
			Reason:           approvalReason,
			AllowedDecisions: append([]string(nil), allowedDecisions...),
		}
		if approval.Validate() != nil {
			s.mu.Unlock()
			return DisconnectUnsupportedEvent
		}
		pending.approval = &approval
	}
	if standaloneRequest {
		s.lifecycle.turnNotified = true
	}
	s.lifecycle.pending = pending
	pending.expiresAt = time.Now().Add(s.deadlines.Request)
	pending.timer = time.AfterFunc(time.Until(pending.expiresAt), func() { s.expirePending(correlation) })
	s.sequence++
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Correlation: correlation}
	if kind == pendingUserInput {
		s.state = providersession.StateWaitingForUserInput
		event.Kind, event.State, event.Summary = providersession.EventUserInputRequested, s.state, "user_input_requested"
		event.UserInput = &providersession.UserInputRequest{Correlation: correlation, PromptRef: requestRef}
	} else {
		s.state = providersession.StateWaitingForApproval
		event.Kind, event.State, event.Summary = providersession.EventApprovalRequested, s.state, "approval_requested"
		approval := cloneApprovalRequest(*pending.approval)
		event.Approval = &approval
	}
	s.mu.Unlock()
	if !s.publish(event, "approval", "accepted", "waiting") {
		return DisconnectAuditFailure
	}
	return ""
}

func serverRequestShapeAllowed(method string, raw json.RawMessage) bool {
	var allowed []string
	switch method {
	case "item/commandExecution/requestApproval":
		allowed = []string{"threadId", "turnId", "itemId", "command", "cwd", "reason", "startedAtMs", "environmentId", "commandActions",
			"approvalId", "additionalPermissions", "networkApprovalContext", "proposedExecpolicyAmendment", "proposedNetworkPolicyAmendments", "availableDecisions"}
	case "item/fileChange/requestApproval":
		allowed = []string{"threadId", "turnId", "itemId", "patch", "reason", "grantRoot", "startedAtMs"}
	case "item/permissions/requestApproval":
		allowed = []string{"threadId", "turnId", "itemId", "permissions", "cwd", "environmentId", "reason", "startedAtMs",
			"additionalPermissions", "networkApprovalContext", "proposedExecpolicyAmendment", "proposedNetworkPolicyAmendments"}
	case "item/tool/requestUserInput":
		allowed = []string{"threadId", "turnId", "itemId", "questions", "autoResolutionMs"}
	default:
		return false
	}
	fields, ok := objectFields(raw, allowed...)
	if !ok {
		return false
	}
	if startedAt, found := fields["startedAtMs"]; found && !validRequestTimestamp(startedAt) {
		return false
	}
	if autoResolution, found := fields["autoResolutionMs"]; found && !explicitJSONNull(autoResolution) {
		return false
	}
	return true
}

// validRequestTimestamp validates the current App Server's optional event
// timestamp without storing or projecting it. It has no approval semantics.
func validRequestTimestamp(raw json.RawMessage) bool {
	var value uint64
	return !explicitJSONNull(raw) && json.Unmarshal(raw, &value) == nil
}

func explicitJSONNull(raw json.RawMessage) bool {
	return strings.TrimSpace(string(raw)) == "null"
}

func absentOrExplicitFalse(fields map[string]json.RawMessage, name string) bool {
	raw, found := fields[name]
	if !found {
		return true
	}
	var value *bool
	return json.Unmarshal(raw, &value) == nil && value != nil && !*value
}

func classifyServerRequest(method string, params serverRequestParams) (pendingKind, string, []string, DisconnectReason) {
	switch method {
	case "item/commandExecution/requestApproval":
		if unsafeApprovalExtension(params) {
			return 0, "", nil, DisconnectUnsupportedEvent
		}
		return pendingCommand, providersession.ApprovalReasonCommandExecution, nil, ""
	case "item/fileChange/requestApproval":
		if strings.TrimSpace(params.GrantRoot) != "" {
			return 0, "", nil, DisconnectUnsupportedEvent
		}
		return pendingFileChange, providersession.ApprovalReasonWorkspaceChange, []string{providersession.DecisionApprove, providersession.DecisionDeny}, ""
	case "item/permissions/requestApproval":
		if !validPermissionProfile(params.Permissions) || unsafeApprovalExtension(params) {
			return 0, "", nil, DisconnectUnsupportedEvent
		}
		return pendingPermission, providersession.ApprovalReasonPermission, []string{providersession.DecisionDeny}, ""
	case "item/tool/requestUserInput", mcpChoiceRequest:
		return pendingUserInput, "", nil, ""
	default:
		return 0, "", nil, DisconnectUnsupportedEvent
	}
}

// Codex may offer to remember a rule alongside a one-time decision.
// Only a matching, explicitly optional suggestion can be discarded.
func optionalPolicySuggestion(params serverRequestParams) bool {
	var proposal []string
	var choices []json.RawMessage
	if !presentJSON(params.ProposedExecpolicyAmendment) ||
		json.Unmarshal(params.ProposedExecpolicyAmendment, &proposal) != nil || len(proposal) == 0 ||
		json.Unmarshal(params.AvailableDecisions, &choices) != nil || len(choices) > 8 {
		return false
	}
	oneTime, suggested := false, false
	for _, choice := range choices {
		var name string
		if json.Unmarshal(choice, &name) == nil {
			if name == "accept" {
				oneTime = true
			}
			continue
		}
		fields, ok := objectFields(choice, "acceptWithExecpolicyAmendment")
		if !ok || suggested {
			return false
		}
		amendment, ok := objectFields(fields["acceptWithExecpolicyAmendment"], "execpolicy_amendment")
		var offered []string
		if !ok || json.Unmarshal(amendment["execpolicy_amendment"], &offered) != nil || !slices.Equal(proposal, offered) {
			return false
		}
		suggested = true
	}
	return oneTime && suggested
}

// commandApprovalDecisions allows only one-time approvals. An offered native
// decline or cancel is preferred to closing the transport for a local denial.
func commandApprovalDecisions(raw json.RawMessage) ([]string, string, bool) {
	if len(raw) == 0 || explicitJSONNull(raw) {
		return []string{providersession.DecisionApprove, providersession.DecisionDeny}, "decline", true
	}
	var choices []json.RawMessage
	if json.Unmarshal(raw, &choices) != nil || len(choices) > 8 {
		return nil, "", false
	}
	approve := false
	denial := ""
	for _, choice := range choices {
		var name string
		if json.Unmarshal(choice, &name) != nil {
			fields, valid := objectFields(choice, "acceptWithExecpolicyAmendment", "applyNetworkPolicyAmendment")
			if !valid || len(fields) != 1 {
				return nil, "", false
			}
			continue
		}
		switch name {
		case "accept":
			approve = true
		case "decline":
			denial = name
		case "cancel":
			if denial == "" {
				denial = name
			}
		case "acceptForSession":
		default:
			return nil, "", false
		}
	}
	if approve {
		return []string{providersession.DecisionApprove, providersession.DecisionDeny}, denial, true
	}
	return []string{providersession.DecisionDeny}, denial, true
}

func cloneApprovalRequest(request providersession.ApprovalRequest) providersession.ApprovalRequest {
	request.AllowedDecisions = append([]string(nil), request.AllowedDecisions...)
	return request
}

func unsafeApprovalExtension(params serverRequestParams) bool {
	return presentJSON(params.AdditionalPermissions) || presentJSON(params.NetworkApprovalContext) || presentJSON(params.ProposedExecpolicyAmendment) || presentJSON(params.ProposedNetworkPolicyChanges)
}

func presentJSON(raw json.RawMessage) bool {
	return len(raw) != 0 && string(raw) != "null"
}

func parseProviderUserInputQuestions(rawQuestions []json.RawMessage, stableWire bool) ([]providerUserInputQuestion, bool) {
	if len(rawQuestions) == 0 || len(rawQuestions) > providersession.MaxUserInputQuestions {
		return nil, false
	}
	questions := make([]providerUserInputQuestion, 0, len(rawQuestions))
	seen := make(map[string]bool, len(rawQuestions))
	for _, raw := range rawQuestions {
		question, ok := parseProviderUserInputQuestion(raw, stableWire)
		if !ok || seen[question.id] {
			return nil, false
		}
		seen[question.id] = true
		questions = append(questions, question)
	}
	return questions, true
}

func parseProviderUserInputQuestion(raw json.RawMessage, stableWire bool) (providerUserInputQuestion, bool) {
	fields, ok := objectFields(raw, "id", "header", "question", "options", "isOther", "isSecret")
	if !ok || !absentOrExplicitFalse(fields, "isSecret") {
		return providerUserInputQuestion{}, false
	}
	allowOther := stableWire && strings.TrimSpace(string(fields["isOther"])) == "true"
	if !allowOther && !absentOrExplicitFalse(fields, "isOther") {
		return providerUserInputQuestion{}, false
	}
	for _, required := range []string{"id", "header", "question"} {
		if _, found := fields[required]; !found {
			return providerUserInputQuestion{}, false
		}
	}
	var question struct {
		ID       string            `json:"id"`
		Header   string            `json:"header"`
		Question string            `json:"question"`
		Options  []json.RawMessage `json:"options"`
	}
	if json.Unmarshal(raw, &question) != nil || !validID(question.ID) || len(question.Options) > 16 {
		return providerUserInputQuestion{}, false
	}
	header, ok := normalizeUserInputDisplayText(question.Header, 128)
	if !ok {
		return providerUserInputQuestion{}, false
	}
	summary, ok := normalizeUserInputDisplayText(question.Question, 512)
	if !ok {
		return providerUserInputQuestion{}, false
	}
	parsed := providerUserInputQuestion{
		id: question.ID, header: header, summary: summary, allowOther: allowOther,
		options: make([]providerUserInputOption, 0, len(question.Options)),
	}
	answers := make(map[string]struct{}, len(question.Options))
	displayLabels := make(map[string]struct{}, len(question.Options))
	for _, raw := range question.Options {
		optionFields, allowed := objectFields(raw, "label", "description")
		if !allowed {
			return providerUserInputQuestion{}, false
		}
		if _, found := optionFields["label"]; !found {
			return providerUserInputQuestion{}, false
		}
		if _, found := optionFields["description"]; !found {
			return providerUserInputQuestion{}, false
		}
		var option struct {
			Label       string `json:"label"`
			Description string `json:"description"`
		}
		if json.Unmarshal(raw, &option) != nil || len(option.Label) > 4096 || len(option.Description) > 4096 || !utf8.ValidString(option.Label) || !utf8.ValidString(option.Description) || strings.ContainsRune(option.Label, '\x00') || strings.ContainsRune(option.Description, '\x00') {
			return providerUserInputQuestion{}, false
		}
		if _, duplicate := answers[option.Label]; duplicate {
			return providerUserInputQuestion{}, false
		}
		label, ok := normalizeUserInputDisplayText(option.Label, 128)
		if !ok {
			return providerUserInputQuestion{}, false
		}
		if stableWire {
			label, ok = nativeChoiceLabel(option.Label, label, parsed.options)
			if !ok {
				return providerUserInputQuestion{}, false
			}
		}
		if _, duplicate := displayLabels[label]; duplicate {
			return providerUserInputQuestion{}, false
		}
		answers[option.Label] = struct{}{}
		displayLabels[label] = struct{}{}
		parsed.options = append(parsed.options, providerUserInputOption{answer: option.Label, label: label, description: option.Description})
	}
	return parsed, true
}

// The provider receives the original label. Make whitespace and nonprinting
// characters survive the single-line display without changing that answer.
func nativeChoiceLabel(value, normalized string, previous []providerUserInputOption) (string, bool) {
	const prefix = "Quoted: "
	reserved := len(value) >= len(prefix) && strings.EqualFold(value[:len(prefix)], prefix)
	hidden := strings.IndexFunc(value, func(r rune) bool {
		return !unicode.IsPrint(r)
	})
	if !reserved && value == normalized && hidden < 0 {
		return value, true
	}

	label := prefix + strings.ReplaceAll(strconv.Quote(value), " ", "\\u0020")
	if len(label) > 128 {
		return "", false
	}
	// The bridge may shorten a case-insensitive duplicate to add a number.
	// Never allow that to truncate a quoted answer.
	for _, option := range previous {
		if strings.EqualFold(option.label, label) {
			return "", false
		}
	}
	return label, true
}

func normalizeUserInputDisplayText(value string, maximum int) (string, bool) {
	if value == "" || len(value) > 4096 || !utf8.ValidString(value) || strings.ContainsRune(value, '\x00') {
		return "", false
	}
	normalized := strings.Join(strings.Fields(value), " ")
	if normalized == "" || len(normalized) > maximum {
		return "", false
	}
	for _, character := range normalized {
		if unicode.IsControl(character) {
			return "", false
		}
	}
	return normalized, true
}

func projectProviderUserInput(questions []providerUserInputQuestion, request providersession.UserInputRequest) (providersession.UserInputPrompt, []pendingUserInputQuestion, bool) {
	prompts := make([]providersession.UserInputPrompt, 0, len(questions))
	mappings := make([]pendingUserInputQuestion, 0, len(questions))
	strictMetadata := len(questions) > 1
	for index, question := range questions {
		ref := request.PromptRef
		if index > 0 {
			ref += "-" + strconv.Itoa(index+1)
		}
		prompt, mapping, ok := projectProviderUserInputQuestion(question, request.Correlation, ref, strictMetadata)
		if !ok {
			return providersession.UserInputPrompt{}, nil, false
		}
		prompts = append(prompts, prompt)
		mappings = append(mappings, mapping)
	}

	prompt := prompts[0]
	if len(prompts) > 1 {
		prompt.Additional = prompts[1:]
	}
	if err := prompt.ValidateFor(request); err != nil {
		return providersession.UserInputPrompt{}, nil, false
	}
	return prompt, mappings, true
}

func projectProviderUserInputQuestion(question providerUserInputQuestion,
	correlation providersession.Correlation,
	ref string,
	strictMetadata bool,
) (providersession.UserInputPrompt, pendingUserInputQuestion, bool) {
	allowOther := question.allowOther && len(question.options) != 0
	strictMetadata = strictMetadata || allowOther
	header, ok := userInputDisplayMetadata(question.header, 128, strictMetadata)
	if !ok {
		return providersession.UserInputPrompt{}, pendingUserInputQuestion{}, false
	}
	prompt := providersession.UserInputPrompt{
		Correlation: correlation, PromptRef: ref, Header: header, Summary: question.summary,
	}
	input := pendingUserInputQuestion{questionID: question.id}
	if len(question.options) == 0 {
		prompt.Kind = providersession.UserInputPromptText
		prompt.MaxTextBytes = 4096
		return prompt, input, true
	}

	prompt.Kind = providersession.UserInputPromptSelectOne
	prompt.MaxSelections = 1
	if allowOther {
		prompt.AllowOther = true
		prompt.MaxTextBytes = 4096
	}
	prompt.Options = make([]providersession.UserInputOption, 0, len(question.options))
	input.answerByOption = make(map[string]string, len(question.options))
	for _, option := range question.options {
		optionRef := providerUserInputOptionReference(correlation, question.id, option)
		if _, duplicate := input.answerByOption[optionRef]; duplicate {
			return providersession.UserInputPrompt{}, pendingUserInputQuestion{}, false
		}
		description, ok := userInputDisplayMetadata(option.description, 512, strictMetadata)
		if !ok {
			return providersession.UserInputPrompt{}, pendingUserInputQuestion{}, false
		}
		prompt.Options = append(prompt.Options, providersession.UserInputOption{
			OptionRef: optionRef, Label: option.label, Description: description,
		})
		input.answerByOption[optionRef] = option.answer
	}
	return prompt, input, true
}

func userInputDisplayMetadata(value string, maximum int, strict bool) (string, bool) {
	if strings.TrimSpace(value) == "" {
		return "", true
	}
	normalized, ok := normalizeUserInputDisplayText(value, maximum)
	if ok {
		for _, character := range normalized {
			if !unicode.IsPrint(character) {
				return "", !strict
			}
		}
		return normalized, true
	}
	// Single-question clients previously received neither of these fields.
	// Keep their valid answer choices if optional display metadata is unsafe.
	return "", !strict
}

func providerUserInputOptionReference(correlation providersession.Correlation, questionID string, option providerUserInputOption) string {
	hash := sha256.New()
	for _, value := range []string{
		correlation.ProcessIncarnationID,
		correlation.ConnectionID,
		correlation.SessionID,
		correlation.InteractionID,
		correlation.ActivityID,
		correlation.RequestID,
		correlation.DecisionID,
		questionID,
		option.answer,
		option.description,
	} {
		_, _ = hash.Write([]byte(value))
		_, _ = hash.Write([]byte{0})
	}
	return fmt.Sprintf("option-%x", hash.Sum(nil))
}

// UserInputPrompt returns a defensive copy of the normalized questions bound
// to the exact current request. Lookup leaves the pending form available for
// one correlated answer.
func (s *Supervisor) UserInputPrompt(ctx context.Context, request providersession.UserInputRequest) (providersession.UserInputPrompt, error) {
	if err := ctx.Err(); err != nil {
		return providersession.UserInputPrompt{}, err
	}
	if err := request.Validate(); err != nil {
		return providersession.UserInputPrompt{}, s.rejectUserInputPrompt(DisconnectUnsupportedEvent, ErrUserInputPromptRejected)
	}
	s.mu.RLock()
	pending := s.lifecycle.pending
	if pending != nil && pending.expired {
		s.mu.RUnlock()
		return providersession.UserInputPrompt{}, ErrUserInputPromptUnavailable
	}
	ready := s.started && s.initialized && s.state == providersession.StateWaitingForUserInput && pending != nil && pending.kind == pendingUserInput
	if !ready {
		s.mu.RUnlock()
		return providersession.UserInputPrompt{}, s.rejectUserInputPrompt(DisconnectDecisionRejected, ErrUserInputPromptUnavailable)
	}
	current := providersession.UserInputRequest{Correlation: pending.correlation, PromptRef: pending.correlation.RequestID}
	if request != current {
		s.mu.RUnlock()
		return providersession.UserInputPrompt{}, s.rejectUserInputPrompt(DisconnectCorrelationMismatch, ErrUserInputPromptRejected)
	}
	if pending.prompt == nil {
		s.mu.RUnlock()
		return providersession.UserInputPrompt{}, s.rejectUserInputPrompt(DisconnectUnsupportedEvent, ErrUserInputPromptUnavailable)
	}
	prompt := cloneUserInputPrompt(*pending.prompt)
	s.mu.RUnlock()
	if err := prompt.ValidateFor(request); err != nil {
		return providersession.UserInputPrompt{}, s.rejectUserInputPrompt(DisconnectUnsupportedEvent, ErrUserInputPromptRejected)
	}
	return prompt, nil
}

func (s *Supervisor) rejectUserInputPrompt(reason DisconnectReason, err error) error {
	s.fail(reason)
	return err
}

func cloneUserInputPrompt(prompt providersession.UserInputPrompt) providersession.UserInputPrompt {
	prompt.Options = slices.Clone(prompt.Options)
	prompt.Additional = slices.Clone(prompt.Additional)
	for index := range prompt.Additional {
		question := &prompt.Additional[index]
		question.Options = slices.Clone(question.Options)
	}
	return prompt
}

// RespondUserInput delivers one exact validated response to the current private
// App Server request. Answer content and provider mapping are used only to build
// this write and are cleared before control returns to the caller.
func (s *Supervisor) RespondUserInput(parent context.Context, response providersession.UserInputResponse) error {
	started := time.Now()
	s.mu.Lock()
	pending := s.lifecycle.pending
	ready := s.started && s.initialized && s.state == providersession.StateWaitingForUserInput && pending != nil && pending.kind == pendingUserInput && pending.prompt != nil && pending.input != nil
	if pending != nil && pending.expired {
		s.mu.Unlock()
		return ErrUserInputResponseUnavailable
	}
	if !ready {
		s.mu.Unlock()
		return s.rejectUserInputResponse(DisconnectDecisionRejected, ErrUserInputResponseUnavailable)
	}
	if response.Correlation != pending.correlation || response.PromptRef != pending.prompt.PromptRef {
		s.mu.Unlock()
		return s.rejectUserInputResponse(DisconnectCorrelationMismatch, ErrUserInputResponseRejected)
	}
	if pending.decisionInFlight {
		s.mu.Unlock()
		return s.rejectUserInputResponse(DisconnectDecisionRejected, ErrUserInputResponseRejected)
	}
	if err := response.ValidateFor(*pending.prompt); err != nil {
		s.mu.Unlock()
		return s.rejectUserInputResponse(DisconnectDecisionRejected, ErrUserInputResponseRejected)
	}
	result, ok := userInputResult(response, pending.input)
	if !ok {
		s.mu.Unlock()
		return s.rejectUserInputResponse(DisconnectDecisionRejected, ErrUserInputResponseRejected)
	}
	client, providerID, correlation := s.client, pending.providerID, pending.correlation
	ctx, cancel := pending.beginResponse(parent, "")
	// Clear all prompt content and private mapping before the provider write.
	pending.prompt = nil
	pending.input = nil
	s.mu.Unlock()
	defer cancel()
	if client == nil || client.respond(ctx, providerID, result) != nil {
		s.handleResponseFailure(pending)
		return ErrUserInputResponseUnavailable
	}
	if !s.auditOperationContext(parent, "user_input", "delivered", "waiting", "user_input_delivered", correlation, started) || s.responseExpired(pending) {
		return ErrUserInputResponseUnavailable
	}
	return nil
}

func userInputResult(response providersession.UserInputResponse, questions []pendingUserInputQuestion) (map[string]any, bool) {
	if len(questions) != 1+len(response.Additional) {
		return nil, false
	}
	if questions[0].mcpChoice {
		return mcpChoiceResult(response, questions[0])
	}
	type nativeAnswer struct {
		Answers []string `json:"answers"`
	}
	result := make(map[string]nativeAnswer, len(questions))
	for index, question := range questions {
		answer := response
		if index > 0 {
			answer = response.Additional[index-1]
		}
		answers := make([]string, 0, len(answer.SelectedOptionRefs)+1)
		if answer.Text != "" {
			answers = append(answers, answer.Text)
		} else {
			for _, optionRef := range answer.SelectedOptionRefs {
				value, found := question.answerByOption[optionRef]
				if !found {
					return nil, false
				}
				answers = append(answers, value)
			}
		}
		result[question.questionID] = nativeAnswer{Answers: answers}
	}
	return map[string]any{"answers": result}, true
}

func (s *Supervisor) rejectUserInputResponse(reason DisconnectReason, err error) error {
	s.fail(reason)
	return err
}

func validPermissionProfile(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "fileSystem", "network")
	if !ok {
		return false
	}
	if network := fields["network"]; presentJSON(network) {
		var permissions struct {
			Enabled *bool `json:"enabled"`
		}
		if _, ok := objectFields(network, "enabled"); !ok || json.Unmarshal(network, &permissions) != nil {
			return false
		}
	}
	fileSystem := fields["fileSystem"]
	if !presentJSON(fileSystem) {
		return true
	}
	var permissions struct {
		Read  []string          `json:"read"`
		Write []string          `json:"write"`
		Depth *uint64           `json:"globScanMaxDepth"`
		Rules []json.RawMessage `json:"entries"`
	}
	if _, ok := objectFields(fileSystem, "read", "write", "globScanMaxDepth", "entries"); !ok ||
		json.Unmarshal(fileSystem, &permissions) != nil || (permissions.Depth != nil && *permissions.Depth == 0) {
		return false
	}
	for _, paths := range [][]string{permissions.Read, permissions.Write} {
		for _, path := range paths {
			if !validPermissionPath(path) {
				return false
			}
		}
	}
	for _, rule := range permissions.Rules {
		fields, ok := objectFields(rule, "access", "path")
		var access string
		if !ok || json.Unmarshal(fields["access"], &access) != nil ||
			(access != "read" && access != "write" && access != "deny") || !validPermissionRulePath(fields["path"]) {
			return false
		}
	}
	return true
}

func validPermissionRulePath(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "type", "path", "pattern", "value")
	var kind string
	if !ok || len(fields) != 2 || json.Unmarshal(fields["type"], &kind) != nil {
		return false
	}
	var path string
	switch kind {
	case "path":
		return json.Unmarshal(fields["path"], &path) == nil && validPermissionPath(path)
	case "glob_pattern":
		return json.Unmarshal(fields["pattern"], &path) == nil && validPermissionPath(path)
	case "special":
		return validPermissionSpecialPath(fields["value"])
	default:
		return false
	}
}

func validPermissionSpecialPath(raw json.RawMessage) bool {
	fields, ok := objectFields(raw, "kind", "path", "subpath")
	var kind string
	if !ok || json.Unmarshal(fields["kind"], &kind) != nil {
		return false
	}
	switch kind {
	case "root", "minimal", "tmpdir", "slash_tmp":
		return len(fields) == 1
	case "project_roots", "unknown":
		var subpath *string
		if subpathValue := fields["subpath"]; len(subpathValue) != 0 &&
			(json.Unmarshal(subpathValue, &subpath) != nil || (subpath != nil && !validPermissionPath(*subpath))) {
			return false
		}
		var path string
		if kind == "project_roots" {
			return len(fields["path"]) == 0
		}
		return json.Unmarshal(fields["path"], &path) == nil && validPermissionPath(path)
	default:
		return false
	}
}

func validPermissionPath(path string) bool {
	return path != "" && len(path) <= maxLocalPathBytes && !strings.ContainsRune(path, '\x00')
}

// Decide maps the existing neutral one-turn approve/deny decision to the
// private App Server response. It cannot grant session access, amend policy,
// answer a user-input request, or approve a permission profile.
func (s *Supervisor) Decide(parent context.Context, decision providersession.ApprovalDecision) error {
	started := time.Now()
	s.mu.Lock()
	if !s.started || !s.initialized || s.state == providersession.StateDisconnected || s.lifecycle.pending == nil {
		s.mu.Unlock()
		return s.rejectDecision(DisconnectDecisionRejected)
	}
	pending := s.lifecycle.pending
	if pending.expired {
		s.mu.Unlock()
		return ErrDecisionRejected
	}
	if pending.kind == pendingUserInput || pending.approval == nil {
		s.mu.Unlock()
		return s.rejectDecision(DisconnectDecisionRejected)
	}
	if decision.Correlation != pending.correlation {
		s.mu.Unlock()
		return s.rejectDecision(DisconnectCorrelationMismatch)
	}
	if pending.decisionInFlight || decision.ValidateFor(*pending.approval) != nil ||
		(s.initialization.StableWire && decision.Decision == providersession.DecisionApprove && pending.presentation == "") {
		s.mu.Unlock()
		return s.rejectDecision(DisconnectDecisionRejected)
	}
	client := s.client
	ctx, cancel := pending.beginResponse(parent, decision.Decision)
	providerID, result := pending.providerID, pending.decisionResult(decision.Decision)
	denialDone := pending.denialDone
	s.mu.Unlock()
	defer cancel()
	if denialDone != nil {
		defer close(denialDone)
	}
	if result == nil {
		s.fail(DisconnectApprovalDenied)
		return ErrDecisionUnavailable
	}
	if client == nil || client.respond(ctx, providerID, result) != nil {
		s.handleResponseFailure(pending)
		return ErrDecisionUnavailable
	}
	if !s.auditOperationContext(parent, "approval", "delivered", "waiting", "approval_delivered", decision.Correlation, started) || s.responseExpired(pending) {
		return ErrDecisionUnavailable
	}
	if decision.Decision == providersession.DecisionDeny {
		// A local denial is terminal for this supervised turn. Closing the
		// private transport prevents provider continuation and cannot select
		// an exec route, replay the prompt, or authorize another request.
		s.fail(DisconnectApprovalDenied)
	}
	return nil
}

// beginResponse is called with the supervisor lock held.
func (pending *pendingRequest) beginResponse(parent context.Context, decision string) (context.Context, context.CancelFunc) {
	ctx, cancel := context.WithDeadline(parent, pending.expiresAt)
	pending.decisionInFlight = true
	if decision == providersession.DecisionDeny {
		pending.denialDone = make(chan struct{})
	}
	pending.cancelResponse = cancel
	return ctx, cancel
}

func (s *Supervisor) responseExpired(pending *pendingRequest) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return pending.expired
}

func (s *Supervisor) handleResponseFailure(pending *pendingRequest) {
	if !s.responseExpired(pending) && time.Now().Before(pending.expiresAt) {
		s.fail(DisconnectTransportClosed)
	}
}

func (pending *pendingRequest) decisionResult(decision string) map[string]any {
	if pending.kind == pendingPermission {
		return map[string]any{"permissions": map[string]any{}}
	}
	if decision == providersession.DecisionApprove {
		return map[string]any{"decision": "accept"}
	}
	if pending.nativeDenial == "" {
		return nil
	}
	return map[string]any{"decision": pending.nativeDenial}
}

func (s *Supervisor) rejectDecision(reason DisconnectReason) error {
	s.fail(reason)
	return ErrDecisionRejected
}

func (s *Supervisor) expirePending(correlation providersession.Correlation) {
	s.mu.Lock()
	if s.state == providersession.StateDisconnected || s.lifecycle.pending == nil ||
		s.lifecycle.pending.correlation != correlation || s.lifecycle.pending.expired || s.lifecycle.pending.timer == nil {
		s.mu.Unlock()
		return
	}
	pending, client := s.lifecycle.pending, s.client
	responseUnclaimed := !pending.decisionInFlight
	pending.expired = true
	if pending.cancelResponse != nil {
		pending.cancelResponse()
	}
	s.mu.Unlock()
	operation := "approval"
	if pending.kind == pendingUserInput {
		operation = "user_input"
	}
	if !s.auditOperation(operation, "expired", "waiting", "request_expired", correlation, time.Time{}) {
		return
	}
	if responseUnclaimed && pending.kind != pendingUserInput && client != nil {
		if response := pending.decisionResult(providersession.DecisionDeny); response != nil {
			ctx, cancel := context.WithTimeout(context.Background(), s.deadlines.Request)
			_ = client.respond(ctx, pending.providerID, response)
			cancel()
		}
	}
	s.fail(DisconnectRequestDeadline)
}

func (s *Supervisor) handleServerRequestResolved(params eventParams) DisconnectReason {
	providerID, ok := providerRequestID(params.RequestID)
	if !ok || !validID(params.ThreadID) {
		return DisconnectMalformedEnvelope
	}
	s.mu.Lock()
	if !s.started || !s.initialized || params.ThreadID != s.lifecycle.threadID {
		s.mu.Unlock()
		return DisconnectEventOrdering
	}
	// Codex can retire a withdrawn question on either side of the
	// interrupted terminal. This never confirms an answer or interruption.
	stopping := s.lifecycle.active && s.lifecycle.cancellation != nil
	cancelled := !s.lifecycle.active && s.state == providersession.StateCancelled
	if withdrawn := s.lifecycle.withdrawnQuestionID; withdrawn != nil && (stopping || cancelled) && s.lifecycle.pending == nil {
		if *withdrawn != providerID {
			s.mu.Unlock()
			return DisconnectCorrelationMismatch
		}
		s.lifecycle.withdrawnQuestionID = nil
		s.mu.Unlock()
		return ""
	}
	if !s.lifecycle.active || s.lifecycle.pending == nil {
		s.mu.Unlock()
		return DisconnectEventOrdering
	}
	pending := s.lifecycle.pending
	if pending.expired {
		s.mu.Unlock()
		return DisconnectRequestDeadline
	}
	if pending.providerID != providerID {
		s.mu.Unlock()
		return DisconnectCorrelationMismatch
	}
	wantState := providersession.StateWaitingForApproval
	if pending.kind == pendingUserInput {
		wantState = providersession.StateWaitingForUserInput
	}
	if !pending.decisionInFlight || s.state != wantState {
		s.mu.Unlock()
		return DisconnectEventOrdering
	}
	if pending.timer != nil {
		pending.timer.Stop()
		pending.timer = nil
	}
	if pending.denialDone != nil {
		// Keep the reader here until Decide finishes auditing delivery.
		// Disconnecting on the acknowledgement would close audit admission,
		// and continuing to read could incorrectly advance the denied turn.
		done, transportClosed := pending.denialDone, s.client.done
		s.mu.Unlock()
		select {
		case <-done:
			return DisconnectApprovalDenied
		case <-transportClosed:
			return ""
		case <-s.shutdownDone:
			return ""
		}
	}
	s.lifecycle.pending = nil
	s.state = providersession.StateRunning
	s.sequence++
	operation, summary := "approval", "approval_resolved"
	if pending.kind == pendingUserInput {
		operation, summary = "user_input", "user_input_resolved"
	}
	event := providersession.Event{ContractVersion: providersession.ContractVersion, Sequence: s.sequence, OccurredAt: nowUTC(), Session: s.session, Kind: providersession.EventStateChanged, State: s.state, Correlation: pending.correlation, Summary: summary}
	s.mu.Unlock()
	if !s.publish(event, operation, "resolved", "running") {
		return DisconnectAuditFailure
	}
	return ""
}

func providerRequestID(raw json.RawMessage) (uint64, bool) {
	var id *uint64
	if len(raw) == 0 || json.Unmarshal(raw, &id) != nil || id == nil {
		return 0, false
	}
	return *id, true
}

// ApprovalPresentation returns the bounded exact action and scope eligible for
// a one-time human approval. A request without details may only be denied.
func (s *Supervisor) ApprovalPresentation(correlation providersession.Correlation) string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	request := s.lifecycle.pending
	if request == nil || request.expired || request.correlation != correlation || request.approval == nil {
		return ""
	}
	return request.presentation
}

func (s *Supervisor) approvalPresentationLocked(kind pendingKind, params serverRequestParams) string {
	switch kind {
	case pendingCommand:
		cwd, valid := boundedLocalPath(params.Cwd)
		if !valid || !validToolText(cwd, maxLocalPathBytes) || strings.ContainsAny(cwd, "\r\n\t") ||
			!validToolText(params.Command, 4096) || strings.TrimSpace(params.Command) == "" {
			return ""
		}
		canonical, err := filepath.EvalSymlinks(cwd)
		if err != nil || canonical != cwd {
			return ""
		}
		if params.EnvironmentID != "" && !validID(params.EnvironmentID) {
			return ""
		}
		for root := range s.lifecycle.declaredRoots {
			if containedPath(root, cwd) {
				title := "Run this command once in " + cwd
				if params.EnvironmentID != "" {
					title += " (environment " + params.EnvironmentID + ")"
				}
				return title + "\n\n" + params.Command
			}
		}
	case pendingFileChange:
		// The stable request refers to the latest file item by ID. A second
		// patch has no defined binding to that item's paths or revision.
		if s.lifecycle.itemType != "fileChange" || params.Patch != "" {
			return ""
		}
		return presentFileChanges(s.lifecycle.itemChanges, s.lifecycle.declaredRoots)
	}
	return ""
}

type providerFileChange struct {
	Path string `json:"path"`
	Diff string `json:"diff"`
	Kind struct {
		Type     string `json:"type"`
		MovePath string `json:"move_path"`
	} `json:"kind"`
}

func projectFileChanges(items []json.RawMessage) []providerFileChange {
	if len(items) == 0 || len(items) > 32 {
		return nil
	}
	changes := make([]providerFileChange, 0, len(items))
	for _, item := range items {
		fields, ok := objectFields(item, "path", "diff", "kind")
		if !ok || !nestedObjectFields(fields["kind"], "type", "move_path") {
			return nil
		}
		var change providerFileChange
		if json.Unmarshal(item, &change) != nil {
			return nil
		}
		changes = append(changes, change)
	}
	return changes
}

// presentFileChanges renders each complete change from the matching native
// file item. Unbounded or out-of-workspace changes are eligible only for denial.
func presentFileChanges(changes []providerFileChange, roots map[string]bool) string {
	if len(changes) == 0 || len(changes) > 32 {
		return ""
	}
	var presentation strings.Builder
	presentation.WriteString("Apply these workspace changes once")
	for _, change := range changes {
		if !changePathAllowed(change.Path, roots) || !validToolText(change.Diff, maxTransientToolBytes) || change.Diff == "" {
			return ""
		}
		switch change.Kind.Type {
		case "add", "delete", "update":
		default:
			return ""
		}
		if change.Kind.MovePath != "" && (change.Kind.Type != "update" || !changePathAllowed(change.Kind.MovePath, roots)) {
			return ""
		}
		presentation.WriteString("\n\n")
		presentation.WriteString(change.Kind.Type)
		presentation.WriteString(" ")
		presentation.WriteString(change.Path)
		if change.Kind.MovePath != "" {
			presentation.WriteString(" → ")
			presentation.WriteString(change.Kind.MovePath)
		}
		presentation.WriteByte('\n')
		presentation.WriteString(change.Diff)
		if presentation.Len() > maxTransientToolBytes {
			return ""
		}
	}
	return presentation.String()
}

func changePathAllowed(path string, roots map[string]bool) bool {
	if path == "" || filepath.Clean(path) != path || !validToolText(path, maxLocalPathBytes) || strings.ContainsAny(path, "\r\n\t") {
		return false
	}
	for root := range roots {
		candidate := path
		if !filepath.IsAbs(candidate) {
			candidate = filepath.Join(root, candidate)
		}
		if candidate == root || !containedPath(root, candidate) {
			continue
		}
		if existingAncestorWithin(root, candidate) {
			return true
		}
	}
	return false
}

// existingAncestorWithin checks the live filesystem boundary for a patch
// target, including additions whose parent directories do not yet exist.
func existingAncestorWithin(root, candidate string) bool {
	for path := candidate; ; path = filepath.Dir(path) {
		_, err := os.Lstat(path)
		if err == nil {
			resolved, err := filepath.EvalSymlinks(path)
			if err != nil || !containedPath(root, resolved) {
				return false
			}
			if path == candidate {
				return true
			}
			info, err := os.Stat(resolved)
			return err == nil && info.IsDir()
		}
		if !errors.Is(err, os.ErrNotExist) || path == root {
			return false
		}
	}
}
