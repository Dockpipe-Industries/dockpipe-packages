package appserversupervisor

// This file deliberately keeps provider JSON-RPC shapes inside the supervisor
// package. It never retains raw frames, error bodies, credentials, or IDs.

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"os"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	PinnedModel                     = "gpt-5.6-terra"
	PinnedReasoningEffort           = "high"
	remoteControlStatusNotification = "remoteControl/status/changed"
	threadStartedNotification       = "thread/started"
	turnStartedNotification         = "turn/started"
	threadSettingsNotification      = "thread/settings/updated"
	mcpStartupNotification          = "mcpServer/startupStatus/updated"
	mcpOAuthNotification            = "mcpServer/oauthLogin/completed"
	globalWarningNotification       = "warning"
	guardianWarningNotification     = "guardianWarning"
	windowsWarningNotification      = "windows/worldWritableWarning"
	windowsSetupNotification        = "windowsSandbox/setupCompleted"
	accountRateLimitsNotification   = "account/rateLimits/updated"
	skillsChangedNotification       = "skills/changed"
	willRepeatField                 = "will" + "Re" + "try"
)

// InitializationConfig is the closed configuration surface used before a
// supervisor becomes ready. Model policy is retained here for later CAS-05
// work, but CAS-04 sends no thread, turn, catalog, or policy request.
type InitializationConfig struct {
	SchemaVersion        string
	RequiredCapabilities []string
	ClientName           string
	ClientVersion        string
	Model                string
	ReasoningEffort      string
	StableWire           bool
	Review               bool
	ManualCompaction     bool
	RateLimitAlert       bool
	// ToolProgress adds safe lifecycle labels to the transient activity sink.
	ToolProgress   bool
	GoalProgress   bool
	inspectionOnly bool
	threadAction   inspectionObserver
}

func (c InitializationConfig) validate() error {
	if c.ManualCompaction && (!c.StableWire || c.inspectionOnly || c.Review || c.GoalProgress || c.RateLimitAlert) {
		return errors.New("manual compaction requires a dedicated stable session")
	}
	if c.GoalProgress && (!c.StableWire || c.inspectionOnly || c.Review) {
		return errors.New("goal progress requires a stable prompt session")
	}
	if c.ToolProgress && (!c.StableWire || c.inspectionOnly) {
		return errors.New("tool progress requires a stable turn session")
	}
	if c.RateLimitAlert && (!c.StableWire || c.inspectionOnly || c.Review) {
		return errors.New("rate limit alerts require a stable prompt session")
	}
	if c.Review && (!c.StableWire || c.inspectionOnly) {
		return errors.New("inline review requires a stable turn session")
	}
	if strings.TrimSpace(c.SchemaVersion) == "" || len(c.RequiredCapabilities) == 0 || strings.TrimSpace(c.ClientName) == "" || strings.TrimSpace(c.ClientVersion) == "" {
		return errors.New("schema, required capabilities, and client identity are required")
	}
	if c.Model != PinnedModel || c.ReasoningEffort != PinnedReasoningEffort {
		return errors.New("model and reasoning effort must use the CAS-01 pinned policy")
	}
	if len(c.RequiredCapabilities) > maxRequiredCapabilities || len(c.SchemaVersion) > maxInitializationValues || len(c.ClientName) > maxInitializationValues || len(c.ClientVersion) > maxInitializationValues || strings.TrimSpace(c.SchemaVersion) != c.SchemaVersion || strings.TrimSpace(c.ClientName) != c.ClientName || strings.TrimSpace(c.ClientVersion) != c.ClientVersion || !safeCapability(c.SchemaVersion) || !validID(c.ClientName) || !safeVersion(c.ClientVersion) {
		return errors.New("initialization values must be bounded safe identifiers")
	}
	// Stable v2 is the only profile established by the initialization
	// projection. It does not negotiate arbitrary optional capabilities.
	if c.SchemaVersion != "v2" || len(c.RequiredCapabilities) != 1 || c.RequiredCapabilities[0] != "stableV2" {
		return errors.New("only the stable v2 initialization profile is supported")
	}
	seen := map[string]bool{}
	for _, capability := range c.RequiredCapabilities {
		if !safeCapability(capability) || seen[capability] {
			return errors.New("required capabilities must be unique safe names")
		}
		seen[capability] = true
	}
	return nil
}

// InitializationInfo is the only initialization result retained by CAS-04.
// Warning summaries are allow-listed classes rather than provider text.
type InitializationInfo struct {
	SchemaVersion         string
	ProviderVersion       string
	IdentityClass         string
	ConfigurationWarnings []string
	Model                 string
	ReasoningEffort       string
}

type protocolClient struct {
	profileDigest [sha256.Size]byte
	stdin         io.WriteCloser
	failFunc      func(DisconnectReason)
	liveness      time.Duration
	stableWire    bool
	readDone      chan struct{}

	mu                sync.Mutex
	nextID            uint64
	echoLimit         int
	pending           map[uint64]pendingRPC
	retiredInterrupts map[uint64]struct{}
	reason            DisconnectReason
	done              chan struct{}
	failOnce          sync.Once
	writer            chan struct{}
	activity          chan struct{}
	eventNotify       func(string, json.RawMessage) DisconnectReason
	requestNotify     func(uint64, string, json.RawMessage) DisconnectReason
}

func newProtocolClient(stdin io.WriteCloser, stdout io.ReadCloser, liveness time.Duration, failFunc func(DisconnectReason)) *protocolClient {
	return newProtocolClientWithNotifications(stdin, stdout, liveness, failFunc, nil)
}

func newProtocolClientWithNotifications(stdin io.WriteCloser, stdout io.ReadCloser, liveness time.Duration, failFunc func(DisconnectReason), notify func(string, json.RawMessage) DisconnectReason) *protocolClient {
	return newProtocolClientWithHandlers(stdin, stdout, liveness, failFunc, notify, nil, false)
}

func newProtocolClientWithHandlers(stdin io.WriteCloser, stdout io.ReadCloser, liveness time.Duration, failFunc func(DisconnectReason), notify func(string, json.RawMessage) DisconnectReason, requestNotify func(uint64, string, json.RawMessage) DisconnectReason, stableWire bool) *protocolClient {
	c := &protocolClient{writer: make(chan struct{}, 1), stableWire: stableWire, readDone: make(chan struct{}), stdin: stdin, failFunc: failFunc, liveness: liveness, pending: map[uint64]pendingRPC{}, done: make(chan struct{}), activity: make(chan struct{}, 1), eventNotify: notify, requestNotify: requestNotify}
	go c.read(stdout)
	go c.watchLiveness()
	return c
}

func (c *protocolClient) respond(ctx context.Context, id uint64, result map[string]any) error {
	return c.write(ctx, map[string]any{"jsonrpc": "2.0", "id": id, "result": result})
}

func (c *protocolClient) initialize(parent context.Context, deadline time.Duration, config InitializationConfig) (InitializationInfo, error) {
	ctx, cancel := context.WithTimeout(parent, deadline)
	defer cancel()
	var optOut []string
	if !config.StableWire || !config.ToolProgress || config.inspectionOnly {
		optOut = append(optOut, remoteControlStatusNotification)
	}
	optOut = append(optOut, threadStartedNotification)
	if !config.Review && !config.ManualCompaction {
		optOut = append(optOut, turnStartedNotification)
	}
	optOut = append(optOut, threadSettingsNotification)
	if !config.ToolProgress {
		optOut = append(optOut, mcpStartupNotification)
	}
	optOut = append(optOut, mcpOAuthNotification)
	if !config.ToolProgress {
		optOut = append(optOut, globalWarningNotification)
	}
	if !config.RateLimitAlert {
		optOut = append(optOut, accountRateLimitsNotification)
	}
	if !config.StableWire || !config.ToolProgress || config.inspectionOnly {
		optOut = append(optOut, skillsChangedNotification)
	}
	if config.inspectionOnly {
		optOut = append(optOut, "account/updated")
	}
	result, err := c.request(ctx, "initialize", map[string]any{
		"clientInfo": map[string]any{"name": config.ClientName, "version": config.ClientVersion},
		"capabilities": map[string]any{
			"optOutNotificationMethods": optOut,
		},
	})
	if err != nil {
		return InitializationInfo{}, err
	}
	info, reason := projectInitialization(result, config)
	if reason != "" {
		c.fail(reason)
		return InitializationInfo{}, errors.New("initialization gate rejected response")
	}
	if config.inspectionOnly {
		var profile initializeResponse
		if err := json.Unmarshal(result, &profile); err != nil || profile.CodexHome == "" {
			return InitializationInfo{}, errors.New("inspection profile missing")
		}
		c.profileDigest = sha256.Sum256([]byte(profile.CodexHome))
	}
	if err := c.notify(ctx, "initialized", map[string]any{}); err != nil {
		return InitializationInfo{}, err
	}
	return info, nil
}

const maxRetiredInterrupts = 64

// ErrSteerRejected indicates that Codex declined only the steering request.
var ErrSteerRejected = errors.New("provider rejected steering input")

var errInterruptRejected = errors.New("provider rejected interruption")

type pendingRPC struct {
	method   string
	response chan json.RawMessage
	applied  <-chan struct{}
}

func (c *protocolClient) request(ctx context.Context, method string, params map[string]any) (json.RawMessage, error) {
	return c.requestOrdered(ctx, method, params, nil)
}

// requestOrdered lets the lifecycle caller install correlation from the reply
// before the protocol reader validates the next notification.
func (c *protocolClient) requestOrdered(ctx context.Context, method string, params map[string]any, applied <-chan struct{}, beforeWrite ...func() error) (json.RawMessage, error) {
	return c.requestWithWriteReceipt(ctx, method, params, applied, nil, beforeWrite...)
}

// written runs synchronously after the full frame reaches the child pipe,
// before waiting for a correlated reply. It is never called on write failure.
func (c *protocolClient) requestWithWriteReceipt(ctx context.Context, method string, params map[string]any,
	applied <-chan struct{}, written func(), beforeWrite ...func() error,
) (json.RawMessage, error) {
	return c.requestWithReplyPolicy(ctx, method, params, applied, written, false, beforeWrite...)
}

func (c *protocolClient) requestThreadAction(ctx context.Context, method string, params map[string]any,
	beforeWrite func() error,
) (json.RawMessage, error) {
	return c.requestWithReplyPolicy(ctx, method, params, nil, nil, true, beforeWrite)
}

func (c *protocolClient) requestWithReplyPolicy(ctx context.Context, method string, params map[string]any,
	applied <-chan struct{}, written func(), keepReply bool, beforeWrite ...func() error,
) (json.RawMessage, error) {
	c.mu.Lock()
	c.nextID++
	id := c.nextID
	response := make(chan json.RawMessage, 1)
	c.pending[id] = pendingRPC{method: method, response: response, applied: applied}
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
	}()
	if err := c.write(ctx, map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params}, beforeWrite...); err != nil {
		if keepReply && !errors.Is(err, ErrClaimRejected) {
			return bufferedActionReply(response, err)
		}
		return nil, err
	}
	if written != nil {
		written()
	}
	select {
	case result := <-response:
		if keepReply || ctx.Err() == nil {
			if result == nil {
				if method == "turn/steer" {
					return nil, ErrSteerRejected
				}
				return nil, errInterruptRejected
			}
			return result, nil
		}
	case <-c.done:
		err := errors.New("transport failed")
		if keepReply {
			return bufferedActionReply(response, err)
		}
		return nil, err
	case <-ctx.Done():
		if keepReply {
			return bufferedActionReply(response, ctx.Err())
		}
	}
	if method == "turn/interrupt" {
		// The lifecycle owner checks for a matching terminal event before
		// deciding whether an unanswered interruption is fatal.
		c.mu.Lock()
		if _, waiting := c.pending[id]; waiting {
			if len(c.retiredInterrupts) >= maxRetiredInterrupts {
				c.mu.Unlock()
				c.fail(DisconnectRequestDeadline)
				return nil, ctx.Err()
			}
			if c.retiredInterrupts == nil {
				c.retiredInterrupts = make(map[uint64]struct{})
			}
			c.retiredInterrupts[id] = struct{}{}
			delete(c.pending, id)
		}
		c.mu.Unlock()
	} else {
		c.fail(DisconnectRequestDeadline)
	}
	return nil, ctx.Err()
}

// A thread action also requires a matching native notice. Preserve a reply
// already correlated by the reader if shutdown races with the requester.
func bufferedActionReply(response <-chan json.RawMessage, err error) (json.RawMessage, error) {
	select {
	case result := <-response:
		if result != nil {
			return result, nil
		}
	default:
	}
	return nil, err
}

func (c *protocolClient) notify(ctx context.Context, method string, params map[string]any) error {
	return c.write(ctx, map[string]any{"jsonrpc": "2.0", "method": method, "params": params})
}

func (c *protocolClient) write(ctx context.Context, value map[string]any, beforeWrite ...func() error) error {
	data, err := json.Marshal(value)
	if err != nil {
		c.fail(DisconnectInitializationRejected)
		return err
	}
	select {
	case c.writer <- struct{}{}:
	case <-c.done:
		return errors.Join(ErrClaimRejected, errors.New("transport failed"))
	case <-ctx.Done():
		return errors.Join(ErrClaimRejected, ctx.Err())
	}
	if err := c.prepareWrite(ctx, beforeWrite); err != nil {
		<-c.writer
		return err
	}

	// Only one side may take the frame. Once the worker owns it, a
	// deadline means delivery is uncertain and the session must close.
	var taken atomic.Bool
	result := make(chan error, 1)
	go func() {
		defer func() { <-c.writer }()
		frame := append(data, '\n')
		select {
		case <-c.done:
			return
		default:
		}
		if ctx.Err() != nil || taken.Swap(true) {
			return
		}
		method, _ := value["method"].(string)
		c.allowInputEcho(method, len(data))
		written, err := c.stdin.Write(frame)
		if err == nil && written != len(frame) {
			err = io.ErrShortWrite
		}
		result <- err
	}()
	select {
	case err = <-result:
	case <-c.done:
		err = errors.New("transport failed")
	case <-ctx.Done():
		err = ctx.Err()
	}
	if !taken.Swap(true) {
		return errors.Join(ErrClaimRejected, err)
	}
	if ctx.Err() != nil {
		c.fail(DisconnectRequestDeadline)
		return ctx.Err()
	}
	if err != nil {
		c.fail(DisconnectTransportClosed)
	}
	return err
}

// ErrClaimRejected proves that the start request never reached stdin.
var ErrClaimRejected = errors.New("continuation claim rejected before dispatch")

func (c *protocolClient) prepareWrite(ctx context.Context, beforeWrite []func() error) error {
	if err := ctx.Err(); err != nil {
		return errors.Join(ErrClaimRejected, err)
	}
	select {
	case <-c.done:
		return errors.Join(ErrClaimRejected, errors.New("transport failed"))
	default:
	}
	for _, claim := range beforeWrite {
		if claim == nil {
			continue
		}
		result := make(chan error, 1)
		go func() {
			if ctx.Err() != nil {
				result <- ctx.Err()
				return
			}
			result <- claim()
		}()
		select {
		case err := <-result:
			if err != nil {
				return errors.Join(ErrClaimRejected, err)
			}
		case <-ctx.Done():
			return errors.Join(ErrClaimRejected, ctx.Err())
		case <-c.done:
			return ErrClaimRejected
		}
		if err := ctx.Err(); err != nil {
			return errors.Join(ErrClaimRejected, err)
		}
	}
	return nil
}

func (c *protocolClient) read(stdout io.ReadCloser) {
	defer close(c.readDone)
	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 4096), maxWireFrameBytes+1)
	scanner.Split(c.frameSplitter())
	for scanner.Scan() {
		c.touch()
		frame := scanner.Bytes()
		if len(frame) >= maxFrameBytes && !c.largeInputEcho(frame) {
			projected, ok := c.projectHistory(frame)
			if !ok {
				c.fail(DisconnectMalformedInput)
				return
			}
			frame = projected
		}
		if !c.handle(frame) {
			return
		}
	}
	if err := scanner.Err(); err != nil {
		if errors.Is(err, os.ErrClosed) {
			c.fail(DisconnectTransportClosed)
			return
		}
		c.fail(DisconnectMalformedInput)
		return
	}
	c.fail(DisconnectTransportClosed)
}

type rpcEnvelope struct {
	JSONRPC json.RawMessage  `json:"jsonrpc"`
	ID      *json.RawMessage `json:"id"`
	Method  *string          `json:"method"`
	Params  json.RawMessage  `json:"params"`
	Result  json.RawMessage  `json:"result"`
	Error   json.RawMessage  `json:"error"`
}

// Only standard pre-execution refusals qualify. Extended error data can
// describe a policy or identity failure, so never infer safety from its text.
func definitiveSteerRefusal(frame []byte) bool {
	envelope, ok := objectFields(frame, "jsonrpc", "id", "error")
	if !ok {
		return false
	}
	fields, ok := objectFields(envelope["error"], "code", "message", "data")
	if !ok || (fields["data"] != nil && string(fields["data"]) != "null") {
		return false
	}
	var message string
	if json.Unmarshal(fields["message"], &message) != nil || strings.TrimSpace(message) == "" {
		return false
	}
	var code int
	if json.Unmarshal(fields["code"], &code) != nil {
		return false
	}
	return code == -32601 || code == -32602
}

func (c *protocolClient) handle(frame []byte) bool {
	var envelope rpcEnvelope
	// Native Codex stdio also omits the version on requests and
	// notifications. Keep that compatibility limited to the stable wire.
	if json.Unmarshal(frame, &envelope) != nil {
		c.fail(DisconnectMalformedEnvelope)
		return false
	}
	omitted := len(envelope.JSONRPC) == 0
	result := envelope.ID != nil && envelope.Method == nil && len(envelope.Result) != 0
	var version string
	invalidVersion := !omitted && (json.Unmarshal(envelope.JSONRPC, &version) != nil || version != "2.0")
	if (omitted && !result && !c.stableWire) || invalidVersion {
		c.fail(DisconnectMalformedEnvelope)
		return false
	}
	if envelope.ID != nil {
		var id uint64
		if json.Unmarshal(*envelope.ID, &id) != nil {
			c.fail(DisconnectMalformedEnvelope)
			return false
		}
		if envelope.Method != nil {
			if strings.TrimSpace(*envelope.Method) == "" || len(envelope.Result) != 0 || len(envelope.Error) != 0 || len(envelope.Params) == 0 || c.requestNotify == nil {
				c.fail(DisconnectMalformedEnvelope)
				return false
			}
			if containsModelReroute(envelope.Params) {
				c.fail(DisconnectModelRerouted)
				return false
			}
			if reason := c.requestNotify(id, *envelope.Method, append(json.RawMessage(nil), envelope.Params...)); reason != "" {
				c.fail(reason)
				return false
			}
			return true
		}
		// Client-originated request IDs remain strictly positive. The current
		// App Server may use zero for an incoming server request, which is
		// valid only on the method-bearing branch above.
		if id == 0 {
			c.fail(DisconnectMalformedEnvelope)
			return false
		}
		if len(envelope.Result) == 0 && len(envelope.Error) == 0 || len(envelope.Result) != 0 && len(envelope.Error) != 0 {
			c.fail(DisconnectMalformedEnvelope)
			return false
		}
		c.mu.Lock()
		if _, retired := c.retiredInterrupts[id]; retired {
			delete(c.retiredInterrupts, id)
			c.mu.Unlock()
			return true
		}
		response, found := c.pending[id]
		delete(c.pending, id)
		c.mu.Unlock()
		if len(envelope.Error) != 0 && response.method != "turn/interrupt" {
			if !found || !c.stableWire || response.method != "turn/steer" || !definitiveSteerRefusal(frame) {
				c.fail(DisconnectProviderError)
				return false
			}
		}
		if !found {
			c.fail(DisconnectCorrelationMismatch)
			return false
		}
		response.response <- append(json.RawMessage(nil), envelope.Result...)
		if response.applied != nil {
			select {
			case <-response.applied:
			case <-c.done:
				return false
			}
		}
		return true
	}
	if envelope.Method == nil || strings.TrimSpace(*envelope.Method) == "" || len(envelope.Result) != 0 || len(envelope.Error) != 0 {
		c.fail(DisconnectMalformedEnvelope)
		return false
	}
	if *envelope.Method == "model/rerouted" || containsModelReroute(envelope.Params) {
		c.fail(DisconnectModelRerouted)
		return false
	}
	if c.eventNotify != nil {
		if reason := c.eventNotify(*envelope.Method, append(json.RawMessage(nil), envelope.Params...)); reason != "" {
			c.fail(reason)
			return false
		}
	}
	return true
}

func (c *protocolClient) watchLiveness() {
	timer := time.NewTimer(c.liveness)
	defer timer.Stop()
	for {
		select {
		case <-c.done:
			return
		case <-c.activity:
			if !timer.Stop() {
				select {
				case <-timer.C:
				default:
				}
			}
			timer.Reset(c.liveness)
		case <-timer.C:
			c.fail(DisconnectLivenessDeadline)
			return
		}
	}
}

func (c *protocolClient) touch() {
	select {
	case c.activity <- struct{}{}:
	default:
	}
}

func (c *protocolClient) fail(reason DisconnectReason) {
	if reason == "" {
		reason = DisconnectInitializationRejected
	}
	c.failOnce.Do(func() {
		c.mu.Lock()
		c.reason = reason
		c.mu.Unlock()
		close(c.done)
		c.failFunc(reason)
	})
}

func (c *protocolClient) failureReason() DisconnectReason {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.reason == "" {
		return DisconnectInitializationRejected
	}
	return c.reason
}

type initializeResponse struct {
	UserAgent      string `json:"userAgent"`
	CodexHome      string `json:"codexHome"`
	PlatformFamily string `json:"platformFamily"`
	PlatformOS     string `json:"platformOs"`
}

func projectInitialization(result json.RawMessage, config InitializationConfig) (InitializationInfo, DisconnectReason) {
	_, ok := objectFields(result, "userAgent", "codexHome", "platformFamily", "platformOs")
	if !ok {
		return InitializationInfo{}, DisconnectUnsupportedSchema
	}
	var response initializeResponse
	if json.Unmarshal(result, &response) != nil || !boundedInitializationValue(response.UserAgent, 256) || !boundedInitializationValue(response.CodexHome, maxLocalPathBytes) || !boundedInitializationValue(response.PlatformFamily, maxInitializationValues) || !boundedInitializationValue(response.PlatformOS, maxInitializationValues) {
		return InitializationInfo{}, DisconnectUnsupportedSchema
	}
	version := initializationUserAgentVersion(response.UserAgent)
	if version == "" {
		return InitializationInfo{}, DisconnectInitializationRejected
	}
	return InitializationInfo{SchemaVersion: config.SchemaVersion, ProviderVersion: version, IdentityClass: "codex_app_server", Model: config.Model, ReasoningEffort: config.ReasoningEffort}, ""
}

func boundedInitializationValue(value string, maximum int) bool {
	return value != "" && len(value) <= maximum && strings.TrimSpace(value) == value
}

var initializationUserAgentVersionPattern = regexp.MustCompile(`[0-9]+(?:\.[0-9]+){1,3}(?:-[a-z0-9]+)?`)

func initializationUserAgentVersion(value string) string {
	version := initializationUserAgentVersionPattern.FindString(value)
	if safeVersion(version) {
		return version
	}
	return ""
}

func warningShapeAllowed(raw json.RawMessage) bool {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return true
	}
	return nestedObjectFields(raw, "code", "message")
}

var versionPattern = regexp.MustCompile(`^[0-9]+(?:\.[0-9]+){1,3}(?:-[a-z0-9]+)?$`)
var capabilityPattern = regexp.MustCompile(`^[a-z][A-Za-z0-9]{0,63}$`)

func safeVersion(version string) bool {
	return len(version) <= 32 && versionPattern.MatchString(version)
}
func safeCapability(capability string) bool { return capabilityPattern.MatchString(capability) }

func classifyWarning(raw json.RawMessage) string {
	var code string
	if json.Unmarshal(raw, &code) != nil {
		var object struct {
			Code string `json:"code"`
		}
		if json.Unmarshal(raw, &object) != nil {
			return "unclassified"
		}
		code = object.Code
	}
	switch code {
	case "config_deprecated", "config_ignored", "config_override":
		return code
	default:
		return "unclassified"
	}
}
