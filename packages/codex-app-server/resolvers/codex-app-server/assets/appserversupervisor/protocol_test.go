package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func beginInitialize(t *testing.T, s *Supervisor, child *fakeChild) (<-chan error, uint64) {
	t.Helper()
	done := make(chan error, 1)
	go func() { done <- s.Start(context.Background()) }()
	scanner := bufio.NewScanner(child.stdinR)
	if !scanner.Scan() {
		t.Fatal("expected initialize request")
	}
	var request struct {
		ID     uint64 `json:"id"`
		Method string `json:"method"`
	}
	if err := json.Unmarshal(scanner.Bytes(), &request); err != nil || request.ID != 1 || request.Method != "initialize" {
		t.Fatalf("initialize request = %s, err=%v", scanner.Text(), err)
	}
	return done, request.ID
}

func response(id uint64, result string) string {
	return `{"jsonrpc":"2.0","id":` + strconv.FormatUint(id, 10) + `,"result":` + result + "}\n"
}

func TestInitializeProjectsOnlyAllowlistedInformation(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	info := s.Initialization()
	if info.SchemaVersion != "v2" || info.ProviderVersion != "0.144.1" || info.IdentityClass != "codex_app_server" || len(info.ConfigurationWarnings) != 0 || info.Model != PinnedModel || info.ReasoningEffort != PinnedReasoningEffort {
		t.Fatalf("unsafe or incomplete initialization projection: %+v", info)
	}
	if event := nextEvent(t, s); event.State != "ready" || event.Summary != "initialized" {
		t.Fatalf("ready event = %+v", event)
	}
}

func TestInitializeAcceptsCodexV2ResultWithoutRedundantJSONRPCVersion(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	started := make(chan error, 1)
	go func() { started <- s.Start(context.Background()) }()
	scanner := bufio.NewScanner(child.stdinR)
	if !scanner.Scan() {
		t.Fatal("expected initialize request")
	}
	var request struct{ ID uint64 }
	if err := json.Unmarshal(scanner.Bytes(), &request); err != nil || request.ID == 0 {
		t.Fatalf("initialize request = %s, err=%v", scanner.Text(), err)
	}
	if _, err := child.stdoutW.Write([]byte(`{"id":` + strconv.FormatUint(request.ID, 10) + `,"result":{"userAgent":"codex/0.144.1","codexHome":"C:/codex","platformFamily":"windows","platformOs":"windows"}}` + "\n")); err != nil {
		t.Fatal(err)
	}
	if !scanner.Scan() {
		t.Fatal("expected initialized notification")
	}
	if err := <-started; err != nil {
		t.Fatal(err)
	}
}

func TestCorrelationMismatchFailsClosed(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	done, id := beginInitialize(t, s, child)
	_, _ = child.stdoutW.Write([]byte(response(id+1, `{}`)))
	if err := <-done; err == nil {
		t.Fatal("expected initialize failure")
	}
	event := nextEvent(t, s)
	if event.State != "disconnected" || event.Summary != string(DisconnectCorrelationMismatch) {
		t.Fatalf("event = %+v", event)
	}
}

func TestRequestIDsAdvanceMonotonically(t *testing.T) {
	child := newFakeChild()
	failures := make(chan DisconnectReason, 1)
	client := newProtocolClient(child.stdinW, child.stdoutR, time.Second, func(reason DisconnectReason) { failures <- reason })
	scanner := bufio.NewScanner(child.stdinR)
	for want := uint64(1); want <= 2; want++ {
		completed := make(chan error, 1)
		go func() {
			_, err := client.request(context.Background(), "test/request", map[string]any{})
			completed <- err
		}()
		if !scanner.Scan() {
			t.Fatal("expected request")
		}
		var request struct {
			ID uint64 `json:"id"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &request); err != nil || request.ID != want {
			t.Fatalf("request ID = %d, want %d (err=%v)", request.ID, want, err)
		}
		_, _ = child.stdoutW.Write([]byte(response(request.ID, `{}`)))
		if err := <-completed; err != nil {
			t.Fatal(err)
		}
	}
	select {
	case reason := <-failures:
		t.Fatalf("unexpected protocol failure: %s", reason)
	default:
	}
	_ = child.stdoutW.Close()
}

func TestMalformedEnvelopeAndProviderErrorFailClosed(t *testing.T) {
	for name, fixture := range map[string]struct {
		frame  string
		reason DisconnectReason
	}{
		"malformed":      {frame: "not-json\n", reason: DisconnectMalformedEnvelope},
		"provider_error": {frame: `{"jsonrpc":"2.0","id":1,"error":{"message":"do not retain"}}` + "\n", reason: DisconnectProviderError},
	} {
		t.Run(name, func(t *testing.T) {
			child := newFakeChild()
			s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
			done, _ := beginInitialize(t, s, child)
			_, _ = child.stdoutW.Write([]byte(fixture.frame))
			if err := <-done; err == nil {
				t.Fatal("expected initialize failure")
			}
			event := nextEvent(t, s)
			if event.State != "disconnected" || event.Summary != string(fixture.reason) {
				t.Fatalf("event = %+v", event)
			}
		})
	}
}

func TestInitializeDeadlineFailsClosed(t *testing.T) {
	child := newFakeChild()
	deadlines := testDeadlines()
	deadlines.Request = 20 * time.Millisecond
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, deadlines)
	done, _ := beginInitialize(t, s, child)
	if err := <-done; err == nil {
		t.Fatal("expected request deadline")
	}
	event := nextEvent(t, s)
	if event.State != "disconnected" || event.Summary != string(DisconnectRequestDeadline) {
		t.Fatalf("event = %+v", event)
	}
}

func TestInitializationRequiresNativeFields(t *testing.T) {
	for _, missing := range []string{"userAgent", "codexHome", "platformFamily", "platformOs"} {
		t.Run(missing, func(t *testing.T) {
			fields := map[string]string{
				"userAgent":      "codex/0.144.1",
				"codexHome":      "C:/codex",
				"platformFamily": "windows",
				"platformOs":     "windows",
			}
			delete(fields, missing)
			data, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			if _, reason := projectInitialization(data, testInitialization()); reason != DisconnectUnsupportedSchema {
				t.Fatalf("missing %s returned %q", missing, reason)
			}
		})
	}
}

func TestCancelledWriterWaitPreservesSession(t *testing.T) {
	client := &protocolClient{writer: make(chan struct{}, 1), done: make(chan struct{})}
	client.writer <- struct{}{}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	err := client.write(ctx, nil)
	if !errors.Is(err, ErrClaimRejected) || !errors.Is(err, context.Canceled) {
		t.Fatalf("queued cancellation = %v", err)
	}
	select {
	case <-client.done:
		t.Fatal("closed before dispatch")
	default:
	}
}

type cancellingWriter struct {
	cancel context.CancelFunc
}

func (w cancellingWriter) Write(data []byte) (int, error) {
	w.cancel()
	return len(data), nil
}
func (cancellingWriter) Close() error { return nil }

func TestCancellationDuringWriteAlwaysDisconnects(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	client := &protocolClient{
		writer:   make(chan struct{}, 1),
		stdin:    cancellingWriter{cancel},
		done:     make(chan struct{}),
		failFunc: func(DisconnectReason) {},
	}
	err := client.write(ctx, nil)
	if !errors.Is(err, context.Canceled) || errors.Is(err, ErrClaimRejected) || client.failureReason() != DisconnectRequestDeadline {
		t.Fatalf("in-flight cancellation = %v, reason = %v", err, client.failureReason())
	}
}

func TestModelRerouteIndicationFailsClosed(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	if err := startInitialized(t, s, child, `{"userAgent":"codex/0.144.1","codexHome":"C:/codex","platformFamily":"windows","platformOs":"windows"}`); err != nil {
		t.Fatal(err)
	}
	_, _ = child.stdoutW.Write([]byte(`{"jsonrpc":"2.0","method":"model/rerouted","params":{}}` + "\n"))
	if ready := nextEvent(t, s); ready.State != "ready" {
		t.Fatalf("event = %+v", ready)
	}
	event := nextEvent(t, s)
	if event.State != "disconnected" || event.Summary != string(DisconnectModelRerouted) {
		t.Fatalf("event = %+v", event)
	}
}

func TestProviderSessionContractContainsNoProtocolLeak(t *testing.T) {
	path := filepath.Join("..", "providersession", "contract.go")
	contents, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	lower := strings.ToLower(string(contents))
	for _, token := range []string{"jsonrpc", "rawmessage", "appserversupervisor", "threadid", "turnid", "itemid", "requestapproval", "requestuserinput", "turn/interrupt", "turn/steer", "thread/start", "thread/read", "thread/resume", "serverrequest/resolved", "model/rerouted", "codex_app_server", "app-server"} {
		if strings.Contains(lower, token) {
			t.Fatalf("provider protocol boundary leak %q in %s", token, path)
		}
	}
}

func TestPipeonIntegrationContainsNoProtocolLeak(t *testing.T) {
	pipeonRoot := os.Getenv("DORKPIPE_TEST_PIPEON_SOURCE")
	editorRoot := os.Getenv("DORKPIPE_TEST_PIPEON_EDITOR_SOURCE")
	if pipeonRoot == "" && editorRoot == "" {
		t.Skip("cross-repository lane requires Pipeon sources")
	}
	paths := []string{}
	adapterPath := ""
	visitedAdapter := false
	for _, configured := range []string{pipeonRoot, editorRoot} {
		if configured == "" {
			continue
		}
		if !filepath.IsAbs(configured) {
			t.Fatal("Pipeon source must be absolute")
		}
		root, err := filepath.EvalSymlinks(configured)
		if err != nil {
			t.Fatal(err)
		}
		if configured == editorRoot {
			adapterPath = filepath.Join(root, "src", "extension.ts")
		}
		before := len(paths)
		if err := filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if entry.IsDir() {
				if entry.Name() == "node_modules" || entry.Name() == "out" || entry.Name() == ".git" {
					return filepath.SkipDir
				}
				return nil
			}
			if strings.HasSuffix(path, ".go") || strings.HasSuffix(path, ".ts") {
				paths = append(paths, path)
				if path == adapterPath {
					visitedAdapter = true
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		if len(paths) == before {
			t.Fatalf("configured source root contains no eligible files: %s", root)
		}
	}
	if editorRoot != "" && !visitedAdapter {
		t.Fatal("editor walk omitted src/extension.ts")
	}
	for _, path := range paths {
		contents, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		lower := strings.ToLower(string(contents))
		for _, token := range []string{"appserversupervisor", "codex_app_server", "app-server", "model/rerouted", "thread/start", "thread/read", "thread/resume", "turn/start", "turn/steer", "turn/interrupt", "requestapproval", "requestuserinput", "serverrequest/resolved", "json.rawmessage", "rawmessage"} {
			if token == "codex_app_server" && filepath.Clean(path) == adapterPath {
				if count := strings.Count(lower, token); count != 1 {
					t.Fatalf("Pipeon adapter selector count = %d in %s, want 1", count, path)
				}
				continue
			}
			if strings.Contains(lower, token) {
				t.Fatalf("app server protocol boundary leak %q in %s", token, path)
			}
		}
	}
}

func TestProtocolClientOffersNoRetryResumeReplayOrFallback(t *testing.T) {
	contents, err := os.ReadFile("protocol.go")
	if err != nil {
		t.Fatal(err)
	}
	lower := strings.ToLower(string(contents))
	for _, forbidden := range []string{"retry", "resume", "replay", "fallback"} {
		if strings.Contains(lower, forbidden) {
			t.Fatalf("forbidden recovery operation %q found in protocol client", forbidden)
		}
	}
}

func TestInitializationRejectsUnnegotiatedProfiles(t *testing.T) {
	config := testInitialization()
	config.RequiredCapabilities = []string{"unsupported"}
	if config.validate() == nil {
		t.Fatal("accepted unknown capability")
	}
}

func TestRejectInvalidDeclaredJSONRPCVersion(t *testing.T) {
	for _, version := range []string{"null", `""`, `"1.0"`} {
		child := newFakeChild()
		s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
		done, _ := beginInitialize(t, s, child)
		_, _ = child.stdoutW.Write([]byte(`{"id":1,"jsonrpc":` + version + `,"result":{}}` + "\n"))
		if <-done == nil || nextEvent(t, s).Summary != string(DisconnectMalformedEnvelope) {
			t.Fatalf("version %s was not rejected at the envelope", version)
		}
	}
}

func TestInitializeAcceptsEscapedJSONRPCVersion(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	done, id := beginInitialize(t, s, child)
	frame := response(id, `{"userAgent":"codex/0.144.1","codexHome":"C:/codex","platformFamily":"windows","platformOs":"windows"}`)
	frame = strings.Replace(frame, `"2.0"`, `"2\u002e0"`, 1)
	if _, err := child.stdoutW.Write([]byte(frame)); err != nil {
		t.Fatal(err)
	}
	if !bufio.NewScanner(child.stdinR).Scan() {
		t.Fatal("expected initialized notification")
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	child.exit(nil)
}

func TestClaimRequiresWriterOwnership(t *testing.T) {
	child := newFakeChild()
	client := newProtocolClient(child.stdinW, child.stdoutR, time.Second, func(DisconnectReason) {})
	defer child.stdoutW.Close()
	client.writer <- struct{}{}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	defer func() { <-client.writer }()
	called := false
	err := client.write(ctx, map[string]any{"method": "turn/start"}, func() error {
		called = true
		return nil
	})
	if err == nil || called {
		t.Fatal("cancelled turn consumed the continuation before writer ownership")
	}
}

func TestClaimRefusalNeverWrites(t *testing.T) {
	child := newFakeChild()
	client := newProtocolClient(child.stdinW, child.stdoutR, time.Second, func(DisconnectReason) {})
	defer child.stdoutW.Close()
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	err := client.write(ctx, map[string]any{"method": "turn/start"}, func() error {
		return context.Canceled
	})
	if !errors.Is(err, context.Canceled) || len(client.writer) != 0 {
		t.Fatal("refused claim must return immediately and release the writer")
	}
}

func TestResumeHistoryBudgetRequiresMatchingStableRequest(t *testing.T) {
	client := protocolClient{stableWire: true, pending: map[uint64]pendingRPC{1: {method: "thread/resume"}}}
	frame := []byte(`{"id":1,"result":{"thread":{"id":"exact","turns":["` + strings.Repeat("a", maxFrameBytes) + `"]},"model":"current"}}`)
	projected, ok := client.projectHistory(frame)
	if !ok || string(projected) != `{"id":1,"result":{"thread":{"id":"exact","turns":[]},"model":"current"}}` {
		t.Fatal("did not retain exact resume metadata")
	}
	client.pending[1] = pendingRPC{}
	if _, ok := client.projectHistory(frame); ok {
		t.Fatal("accepted an oversized ordinary response")
	}
}

type recordingStdin struct {
	attempt chan struct{}
}

func (writer recordingStdin) Write(data []byte) (int, error) {
	select {
	case writer.attempt <- struct{}{}:
	default:
	}
	return len(data), nil
}

func (recordingStdin) Close() error {
	return nil
}

func TestClaimTimeoutCannotDispatchAfterReturn(t *testing.T) {
	child := newFakeChild()
	writer := recordingStdin{attempt: make(chan struct{}, 1)}
	client := newProtocolClient(writer, child.stdoutR, time.Second, func(DisconnectReason) {})
	defer child.stdoutW.Close()
	started, release, finished := make(chan struct{}), make(chan struct{}), make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := make(chan error, 1)
	go func() {
		result <- client.write(ctx, map[string]any{"method": "turn/start"}, func() error {
			close(started)
			<-release
			close(finished)
			return nil
		})
	}()
	<-started
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, ErrClaimRejected) {
			t.Fatalf("unexpected cancellation: %v", err)
		}
	case <-time.After(time.Second):
		close(release)
		t.Fatal("stalled claim held the caller")
	}
	close(release)
	<-finished
	select {
	case <-writer.attempt:
		t.Fatal("late claim wrote to the provider")
	case <-time.After(50 * time.Millisecond):
	}
}

func TestFrameSplitterResetsAcrossPartialReadsAndEOF(t *testing.T) {
	client := protocolClient{}
	split := client.frameSplitter()
	for _, prefix := range []string{"abc", "abcd", "abcd\r"} {
		if advance, token, err := split([]byte(prefix), false); advance != 0 || token != nil || err != nil {
			t.Fatal("consumed partial line")
		}
	}
	advance, token, err := split([]byte("abcd\r\nx\ny"), false)
	if advance != 6 || string(token) != "abcd" || err != nil {
		t.Fatal("invalid first frame")
	}
	advance, token, err = split([]byte("x\ny"), true)
	if advance != 2 || string(token) != "x" || err != nil {
		t.Fatal("skipped newline on next frame")
	}
	advance, token, err = split([]byte("y"), true)
	if advance != 1 || string(token) != "y" || err != nil {
		t.Fatal("lost final unterminated frame")
	}
}

func TestMultipleLateInterruptRepliesAreRetiredExactlyOnce(t *testing.T) {
	child := newFakeChild()
	writer := recordingStdin{attempt: make(chan struct{}, 2)}
	client := newProtocolClient(writer, child.stdoutR, 3*time.Second, func(DisconnectReason) {})
	defer child.stdoutW.Close()
	for i := 0; i < 2; i++ {
		ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
		_, err := client.request(ctx, "turn/interrupt", map[string]any{})
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("unexpected interrupt result: %v", err)
		}
	}
	if len(writer.attempt) != 2 {
		t.Fatal("interrupts were not sent")
	}
	for _, id := range []uint64{1, 2} {
		if !client.handle([]byte(response(id, "{}"))) {
			t.Fatalf("lost retired interrupt %d", id)
		}
	}
	if client.handle([]byte(response(1, "{}"))) || client.failureReason() != DisconnectCorrelationMismatch {
		t.Fatal("accepted duplicate interrupt reply")
	}
}

func TestSplitCRLFDoesNotReducePayloadLimit(t *testing.T) {
	client := protocolClient{}
	data := []byte(strings.Repeat("x", maxFrameBytes-1) + "\r\n")
	split := client.frameSplitter()
	if _, _, err := split(data[:maxFrameBytes], false); err != nil {
		t.Fatal(err)
	}
	advance, frame, err := split(data, false)
	if err != nil || advance != len(data) || len(frame) != maxFrameBytes-1 {
		t.Fatal("rejected split CRLF at the maximum payload size")
	}
	data[len(data)-1] = 'x'
	if _, _, err := split(data, false); !errors.Is(err, bufio.ErrTooLong) {
		t.Fatal("allowed an oversized ordinary frame")
	}
}

func TestCatalogDefaultMatchesOmittedReasoningSelection(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "agents-provider.json"))
	if err != nil {
		t.Fatal(err)
	}
	var descriptor struct {
		DefaultEffort string `json:"default_effort"`
	}
	if err := json.Unmarshal(data, &descriptor); err != nil {
		t.Fatal(err)
	}
	if descriptor.DefaultEffort != PinnedReasoningEffort {
		t.Fatalf("catalog default %q differs from the adapter default", descriptor.DefaultEffort)
	}
}

func TestStableSteerRefusalRequiresDefinitiveCorrelatedReply(t *testing.T) {
	const invalidParams = `{"id":1,"error":{"code":-32602,"message":"invalid input"}}`
	for _, test := range []struct {
		name        string
		method      string
		frame       string
		recoverable bool
	}{
		{"invalid parameters", "turn/steer", invalidParams, true},
		{"unsupported method", "turn/steer", `{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"unsupported","data":null}}`, true},
		{"different operation", "turn/start", invalidParams, false},
		{"unknown id", "turn/steer", `{"id":2,"error":{"code":-32602,"message":"unexpected"}}`, false},
		{"duplicate id", "turn/steer", `{"id":2,"id":1,"error":{"code":-32602,"message":"unexpected"}}`, false},
		{"internal failure", "turn/steer", `{"id":1,"error":{"code":-32603,"message":"internal"}}`, false},
		{"extra policy data", "turn/steer", `{"id":1,"error":{"code":-32602,"message":"invalid","data":{"model":"other"}}}`, false},
		{"duplicate code", "turn/steer", `{"id":1,"error":{"code":-32603,"code":-32602,"message":"invalid"}}`, false},
		{"missing message", "turn/steer", `{"id":1,"error":{"code":-32602}}`, false},
		{"null error", "turn/steer", `{"id":1,"error":null}`, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			reply := make(chan json.RawMessage, 1)
			client := &protocolClient{
				stableWire: true,
				pending:    map[uint64]pendingRPC{1: {method: test.method, response: reply}},
				done:       make(chan struct{}),
				failFunc:   func(DisconnectReason) {},
			}
			if client.handle([]byte(test.frame)) != test.recoverable {
				t.Fatal("unexpected reply disposition")
			}
			if test.recoverable {
				if len(reply) != 1 || <-reply != nil || client.reason != "" {
					t.Fatal("expected a local refusal without disconnect")
				}
			} else if len(reply) != 0 || client.reason == "" {
				t.Fatal("unexpected reply did not disconnect")
			}
		})
	}
}
