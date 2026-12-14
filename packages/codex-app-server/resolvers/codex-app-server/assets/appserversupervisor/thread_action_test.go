package appserversupervisor

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"reflect"
	"strings"
	"testing"
	"time"
)

const (
	threadActionFixtureID       = "native-thread"
	threadActionFixtureTitle    = "Reviewed title"
	threadActionFixtureExpected = threadActionFixtureTitle + "\n2025-01-01T00:00:00Z"
)

func threadActionRequestFixture(action string) ThreadActionRequest {
	request := ThreadActionRequest{
		Action: action, Thread: threadActionFixtureID, Expected: threadActionFixtureExpected,
		Search: "title", Cursor: "native+page/2", IncludeDescendants: action == "archive",
	}
	if action == "rename" {
		request.Name = "New reviewed name"
	}
	return request
}

func TestThreadActionValidatesExactReviewedOptionAndName(t *testing.T) {
	for _, action := range []string{"archive", "rename", "restore"} {
		if err := threadActionRequestFixture(action).Validate(); err != nil {
			t.Fatalf("valid %s request failed: %v", action, err)
		}
	}
	bounded := threadActionRequestFixture("rename")
	bounded.Name = strings.Repeat("é", 128)
	bounded.Expected = bounded.Name + "\n2025-01-01T00:00:00Z"
	if err := bounded.Validate(); err != nil {
		t.Fatalf("exact UTF-8 byte limit was rejected: %v", err)
	}
	for _, name := range []string{"", " other", "other ", "two  spaces", "two\nlines", "unsafe\u202e", strings.Repeat("é", 129)} {
		invalid := threadActionRequestFixture("rename")
		invalid.Name = name
		if err := invalid.Validate(); err == nil {
			t.Fatalf("rename accepted invalid name %q", name)
		}
	}
	for _, expected := range []string{
		"missing timestamp", " leading\n2025-01-01T00:00:00Z", "old\n1969-12-31T23:59:59Z",
		"title\n2025-01-01T00:00:00+00:00", "title\n2025-01-01T00:00:00.0Z", "title\n2025-02-30T00:00:00Z",
	} {
		invalid := threadActionRequestFixture("archive")
		invalid.Expected = expected
		if err := invalid.Validate(); err == nil {
			t.Fatalf("archive accepted invalid metadata %q", expected)
		}
	}
	for _, mutate := range []func(*ThreadActionRequest){
		func(request *ThreadActionRequest) { request.Action = "delete" },
		func(request *ThreadActionRequest) { request.Thread = "native/other" },
		func(request *ThreadActionRequest) { request.Name = "unexpected rename" },
		func(request *ThreadActionRequest) { request.Search = "line\nline" },
		func(request *ThreadActionRequest) { request.Cursor = "cursor with spaces" },
		func(request *ThreadActionRequest) { request.IncludeDescendants = true },
	} {
		invalid := threadActionRequestFixture("restore")
		mutate(&invalid)
		if err := invalid.Validate(); err == nil {
			t.Fatal("restore accepted an invalid action, filter, target or payload")
		}
	}
}

func TestThreadActionRequiresCascadeConsentBeforeLaunching(t *testing.T) {
	request := threadActionRequestFixture("archive")
	request.IncludeDescendants = false
	launched := false
	launcher := fakeLauncher{start: func(context.Context) (Child, error) {
		launched = true
		return nil, errors.New("unexpected launch")
	}}
	err := applyThreadAction(context.Background(), launcher, t.TempDir(), request)
	if launched || !errors.Is(err, errInvalidThreadAction) {
		t.Fatalf("archive without native cascade consent reached startup: %v", err)
	}
}

func TestThreadActionUsesExactScopedTargetAndConfirmsNativeReplyAndNotice(t *testing.T) {
	for _, test := range []struct {
		action      string
		method      string
		notice      string
		noticeFirst bool
	}{
		{action: "archive", method: "thread/archive", notice: "thread/archived", noticeFirst: true},
		{action: "restore", method: "thread/unarchive", notice: "thread/unarchived"},
		{action: "rename", method: "thread/name/set", notice: "thread/name/updated"},
	} {
		t.Run(test.action, func(t *testing.T) {
			workspace := t.TempDir()
			request := threadActionRequestFixture(test.action)
			child, scanner, done, _ := startThreadActionFixture(t, workspace, request, nil)
			writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
			sendNotification(t, child, "thread/status/changed", `{"threadId":"native-thread","status":{"type":"notLoaded"}}`)
			writeThreadActionRead(t, child, scanner, workspace, request.Thread, "idle")
			want := map[string]any{"threadId": request.Thread}
			if test.action == "rename" {
				want["name"] = request.Name
			}
			params := threadActionFixtureParams(t, scanner, test.method, 4)
			if !reflect.DeepEqual(params, want) {
				t.Fatalf("native action arguments = %+v, want %+v", params, want)
			}
			fields := map[string]any{"threadId": request.Thread}
			if test.action == "rename" {
				fields["threadName"] = request.Name
			}
			if test.noticeFirst {
				sendNotification(t, child, test.notice, threadActionFixtureJSON(t, fields))
			}
			reply := "{}"
			if test.action == "restore" {
				reply = threadActionFixtureThread(t, workspace, request.Thread, "notLoaded")
			}
			writeThreadActionResponse(t, child, 4, reply)
			if !test.noticeFirst {
				sendNotification(t, child, test.notice, threadActionFixtureJSON(t, fields))
			}
			if err := <-done; err != nil {
				t.Fatalf("valid action failed: %v", err)
			}
			if scanner.Scan() {
				t.Fatalf("unexpected native RPC after the action: %s", scanner.Text())
			}
		})
	}
}

func TestThreadActionRejectsStaleOrUnscopedSelectionBeforeWrite(t *testing.T) {
	for _, test := range []struct {
		name string
		act  func(*testing.T, *fakeChild, *bufio.Scanner, string, ThreadActionRequest)
	}{
		{
			name: "reviewed title replaced",
			act: func(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace string, request ThreadActionRequest) {
				writeThreadActionPage(t, child, scanner, workspace, request, "Different title")
			},
		},
		{
			name: "read from another workspace",
			act: func(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace string, request ThreadActionRequest) {
				writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
				writeThreadActionRead(t, child, scanner, t.TempDir(), request.Thread, "idle")
			},
		},
		{
			name: "title changed after listing",
			act: func(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace string, request ThreadActionRequest) {
				writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
				_ = threadActionFixtureParams(t, scanner, "thread/read", 3)
				thread := map[string]any{
					"cwd": workspace, "id": request.Thread, "name": "Rename raced this lookup",
					"turns": []any{}, "status": map[string]string{"type": "notLoaded"},
				}
				body := threadActionFixtureJSON(t, map[string]any{"thread": thread})
				writeThreadActionResponse(t, child, 3, body)
			},
		},
		{
			name: "active thread",
			act: func(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace string, request ThreadActionRequest) {
				writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
				writeThreadActionRead(t, child, scanner, workspace, request.Thread, "active")
			},
		},
		{
			name: "unsolicited action notice",
			act: func(t *testing.T, child *fakeChild, scanner *bufio.Scanner, _ string, _ ThreadActionRequest) {
				_ = lifecycleRequest(t, scanner, "thread/list", 2)
				sendNotification(t, child, "thread/archived", `{"threadId":"native-thread"}`)
			},
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			workspace := t.TempDir()
			request := threadActionRequestFixture("archive")
			child, scanner, done, _ := startThreadActionFixture(t, workspace, request, nil)
			test.act(t, child, scanner, workspace, request)
			if scanner.Scan() {
				t.Fatalf("invalid preflight allowed an extra RPC: %s", scanner.Text())
			}
			if err := <-done; err == nil || errors.Is(err, ErrThreadActionUnconfirmed) {
				t.Fatalf("pre-dispatch refusal did not preserve definite failure: %v", err)
			}
		})
	}
}

func TestThreadActionMarksUncertainDeliveryWithoutExactReplyAndNotice(t *testing.T) {
	for _, test := range []struct {
		name string
		act  func(*testing.T, *fakeChild, context.CancelFunc)
	}{
		{
			name: "unexpected fields in reply",
			act: func(t *testing.T, child *fakeChild, _ context.CancelFunc) {
				sendNotification(t, child, "thread/name/updated", `{"threadId":"native-thread","threadName":"New reviewed name"}`)
				writeThreadActionResponse(t, child, 4, `{"extra":true}`)
			},
		},
		{
			name: "wrong notice thread",
			act: func(t *testing.T, child *fakeChild, _ context.CancelFunc) {
				writeThreadActionResponse(t, child, 4, "{}")
				sendNotification(t, child, "thread/name/updated", `{"threadId":"foreign","threadName":"New reviewed name"}`)
			},
		},
		{
			name: "wrong applied name",
			act: func(t *testing.T, child *fakeChild, _ context.CancelFunc) {
				sendNotification(t, child, "thread/name/updated", `{"threadId":"native-thread","threadName":"Altered"}`)
			},
		},
		{
			name: "no scoped notice",
			act: func(t *testing.T, child *fakeChild, cancel context.CancelFunc) {
				writeThreadActionResponse(t, child, 4, "{}")
				cancel()
			},
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			workspace := t.TempDir()
			request := threadActionRequestFixture("rename")
			child, scanner, done, cancel := startThreadActionFixture(t, workspace, request, nil)
			writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
			writeThreadActionRead(t, child, scanner, workspace, request.Thread, "notLoaded")
			_ = lifecycleRequest(t, scanner, "thread/name/set", 4)
			test.act(t, child, cancel)
			if err := <-done; !errors.Is(err, ErrThreadActionUnconfirmed) {
				t.Fatalf("possible native change was reported as a definite outcome: %v", err)
			}
			if scanner.Scan() {
				t.Fatalf("uncertain action sent an extra RPC: %s", scanner.Text())
			}
		})
	}
}

func TestThreadActionRejectsRestoreReplyOutsideVerifiedScope(t *testing.T) {
	workspace := t.TempDir()
	request := threadActionRequestFixture("restore")
	for _, test := range []struct {
		workspace string
		thread    string
		status    string
	}{
		{workspace: t.TempDir(), thread: request.Thread, status: "idle"},
		{workspace: workspace, thread: "foreign", status: "idle"},
		{workspace: workspace, thread: request.Thread, status: "active"},
	} {
		reply := threadActionFixtureThread(t, test.workspace, test.thread, test.status)
		if validThreadActionReply(json.RawMessage(reply), workspace, request) {
			t.Fatalf("restore accepted an invalid response: %s", reply)
		}
	}

	if reason := inspectionNotifications()("thread/archived", json.RawMessage(`{"threadId":"native-thread"}`)); reason != DisconnectUnsupportedEvent {
		t.Fatalf("ordinary inspection accepted an action notice: %s", reason)
	}
}

func TestThreadActionAcceptsArchiveDescendantsWithoutUsingThemAsConfirmation(t *testing.T) {
	for _, parentNotice := range []bool{false, true} {
		name := "descendants only"
		if parentNotice {
			name = "includes selected thread"
		}
		t.Run(name, func(t *testing.T) {
			workspace := t.TempDir()
			request := threadActionRequestFixture("archive")
			child, scanner, done, _ := startThreadActionFixture(t, workspace, request, nil)
			writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
			writeThreadActionRead(t, child, scanner, workspace, request.Thread, "idle")
			params := threadActionFixtureParams(t, scanner, "thread/archive", 4)
			if want := (map[string]any{"threadId": request.Thread}); !reflect.DeepEqual(params, want) {
				t.Fatalf("archive dispatched unexpected native arguments: %+v", params)
			}
			writeThreadActionResponse(t, child, 4, "{}")
			sendNotification(t, child, "thread/archived", `{"threadId":"grandchild-thread"}`)
			sendNotification(t, child, "thread/archived", `{"threadId":"child-thread"}`)
			if parentNotice {
				sendNotification(t, child, "thread/archived", `{"threadId":"native-thread"}`)
				if err := <-done; err != nil {
					t.Fatalf("the consented cascade prevented confirmation: %v", err)
				}
			} else {
				_ = child.stdoutW.Close()
				if err := <-done; !errors.Is(err, ErrThreadActionUnconfirmed) || errors.Is(err, ErrThreadActionConfirmed) {
					t.Fatalf("descendants falsely confirmed the selected thread: %v", err)
				}
			}
			if scanner.Scan() {
				t.Fatalf("archive sent an additional native request: %s", scanner.Text())
			}
		})
	}
}

func TestThreadActionKeepsExactReplyAndNoticeWhenTransportCloses(t *testing.T) {
	workspace := t.TempDir()
	request := threadActionRequestFixture("rename")
	child := newFakeChild()
	releaseWriter := make(chan struct{})
	defer close(releaseWriter)
	native := threadActionBlockedWriter{
		exitOnCloseChild: exitOnCloseChild{child}, release: releaseWriter,
	}
	scanner, done, _ := startThreadActionWithChild(t, workspace, request, child, native)
	writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
	writeThreadActionRead(t, child, scanner, workspace, request.Thread, "idle")
	_ = lifecycleRequest(t, scanner, "thread/name/set", 4)
	sendNotification(t, child, "thread/name/updated", `{"threadId":"native-thread","threadName":"New reviewed name"}`)
	writeThreadActionResponse(t, child, 4, "{}")
	if err := child.stdoutW.Close(); err != nil {
		t.Fatal(err)
	}

	// The writer stays blocked after sending the frame, so the reader observes
	// the reply, confirmation and EOF before the action caller resumes.
	if err := <-done; err != nil {
		t.Fatalf("closed transport erased an already confirmed rename: %v", err)
	}
}

type threadActionBlockedWriter struct {
	exitOnCloseChild
	release <-chan struct{}
}

func (c threadActionBlockedWriter) Stdin() io.WriteCloser { return c }

func (c threadActionBlockedWriter) Write(data []byte) (int, error) {
	count, err := c.exitOnCloseChild.Write(data)
	if bytes.Contains(data, []byte(`"method":"thread/name/set"`)) {
		<-c.release
	}
	return count, err
}

func TestThreadActionSeparatesShutdownUncertaintyFromConfirmedWrite(t *testing.T) {
	workspace := t.TempDir()
	request := threadActionRequestFixture("archive")
	shutdownChild := newBudgetShutdownChild()
	child, scanner, done, _ := startThreadActionFixture(t, workspace, request, shutdownChild)
	writeThreadActionPage(t, child, scanner, workspace, request, threadActionFixtureTitle)
	writeThreadActionRead(t, child, scanner, workspace, request.Thread, "idle")
	_ = lifecycleRequest(t, scanner, "thread/archive", 4)
	writeThreadActionResponse(t, child, 4, "{}")
	sendNotification(t, child, "thread/archived", `{"threadId":"native-thread"}`)
	if err := <-done; !errors.Is(err, ErrInspectionShutdownUnconfirmed) ||
		!errors.Is(err, ErrThreadActionConfirmed) || errors.Is(err, ErrThreadActionUnconfirmed) {
		t.Fatalf("child exit uncertainty altered a confirmed native action: %v", err)
	}
}

func TestThreadActionDoesNotConfirmPreflightRefusalWithShutdownUncertainty(t *testing.T) {
	workspace := t.TempDir()
	request := threadActionRequestFixture("archive")
	child, scanner, done, _ := startThreadActionFixture(t, workspace, request, newBudgetShutdownChild())
	writeThreadActionPage(t, child, scanner, workspace, request, "abandoned review")
	if err := <-done; !errors.Is(err, ErrInspectionShutdownUnconfirmed) ||
		errors.Is(err, ErrThreadActionConfirmed) || errors.Is(err, ErrThreadActionUnconfirmed) {
		t.Fatalf("preflight refusal was confused with a possible write: %v", err)
	}
}

func startThreadActionFixture(t *testing.T, workspace string, request ThreadActionRequest,
	shutdownChild *budgetShutdownChild,
) (*fakeChild, *bufio.Scanner, <-chan error, context.CancelFunc) {
	t.Helper()
	child := newFakeChild()
	var native Child = exitOnCloseChild{child}
	if shutdownChild != nil {
		child, native = shutdownChild.fakeChild, shutdownChild
	}
	scanner, done, cancel := startThreadActionWithChild(t, workspace, request, child, native)
	return child, scanner, done, cancel
}

func startThreadActionWithChild(t *testing.T, workspace string, request ThreadActionRequest,
	child *fakeChild, native Child,
) (*bufio.Scanner, <-chan error, context.CancelFunc) {
	t.Helper()
	return startMetadataFixture(t, child, native, func(ctx context.Context, launcher Launcher) error {
		return applyThreadAction(ctx, launcher, workspace, request)
	})
}

func startMetadataFixture(t *testing.T, child *fakeChild, native Child,
	run func(context.Context, Launcher) error,
) (*bufio.Scanner, <-chan error, context.CancelFunc) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	t.Cleanup(func() {
		cancel()
		_ = child.stdinR.Close()
		_ = child.stdoutW.Close()
		child.exit(nil)
	})
	done := make(chan error, 1)
	go func() {
		launcher := fakeLauncher{start: func(context.Context) (Child, error) { return native, nil }}
		done <- run(ctx, launcher)
	}()
	scanner := bufio.NewScanner(child.stdinR)
	_ = lifecycleRequest(t, scanner, "initialize", 1)
	writeThreadActionResponse(t, child, 1, `{"userAgent":"codex/0.144.1","codexHome":"/fixture","platformFamily":"unix","platformOs":"linux"}`)
	sendNotification(t, child, "configWarning", `{"summary":"fixture warning"}`)
	if !scanner.Scan() || !strings.Contains(scanner.Text(), `"method":"initialized"`) {
		t.Fatal("expected inspection-mode initialized notice")
	}
	return scanner, done, cancel
}

func writeThreadActionPage(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace string, request ThreadActionRequest, title string) {
	t.Helper()
	params := threadActionFixtureParams(t, scanner, "thread/list", 2)
	want := map[string]any{
		"cwd": workspace, "limit": float64(32), "useStateDbOnly": true, "sortKey": "updated_at",
		"sortDirection": "desc", "archived": request.Action == "restore", "searchTerm": request.Search, "cursor": request.Cursor,
	}
	if !reflect.DeepEqual(params, want) {
		t.Fatalf("native listing changed the reviewed page: %+v, want %+v", params, want)
	}
	row := map[string]any{"cwd": workspace, "id": request.Thread, "name": title, "updatedAt": 1735689600}
	writeThreadActionResponse(t, child, 2, threadActionFixtureJSON(t, map[string]any{"data": []any{row}}))
}

func writeThreadActionRead(t *testing.T, child *fakeChild, scanner *bufio.Scanner, workspace, threadID, status string) {
	t.Helper()
	params := threadActionFixtureParams(t, scanner, "thread/read", 3)
	if want := (map[string]any{"threadId": threadID, "includeTurns": false}); !reflect.DeepEqual(params, want) {
		t.Fatalf("thread action did not use a metadata-only read: %+v", params)
	}
	writeThreadActionResponse(t, child, 3, threadActionFixtureThread(t, workspace, threadID, status))
}

func threadActionFixtureParams(t *testing.T, scanner *bufio.Scanner, method string, id uint64) map[string]any {
	t.Helper()
	envelope := lifecycleRequest(t, scanner, method, id)
	params, ok := envelope["params"].(map[string]any)
	if !ok {
		t.Fatalf("native request has no params object: %+v", envelope)
	}
	return params
}

func threadActionFixtureThread(t *testing.T, workspace, threadID, status string) string {
	t.Helper()
	statusProjection := map[string]any{"type": status}
	if status == "active" {
		statusProjection["activeFlags"] = []string{}
	}
	thread := map[string]any{
		"cwd": workspace, "id": threadID, "name": threadActionFixtureTitle, "updatedAt": 1735689594,
		"turns": []any{}, "status": statusProjection,
	}
	return threadActionFixtureJSON(t, map[string]any{"thread": thread})
}

func threadActionFixtureJSON(t *testing.T, fields map[string]any) string {
	t.Helper()
	body, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func writeThreadActionResponse(t *testing.T, child *fakeChild, id uint64, body string) {
	t.Helper()
	if _, err := child.stdoutW.Write([]byte(response(id, body))); err != nil {
		t.Fatal(err)
	}
}
