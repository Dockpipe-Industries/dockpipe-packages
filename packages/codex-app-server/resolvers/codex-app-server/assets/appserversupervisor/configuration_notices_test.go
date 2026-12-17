package appserversupervisor

import (
	"context"
	"encoding/json"
	"testing"
)

func TestAccountNoticesRequireAnActiveTurnAndStableShape(t *testing.T) {
	s := &Supervisor{
		started:        true,
		initialized:    true,
		initialization: InitializationConfig{StableWire: true},
	}
	const update = "account/updated"
	const login = "account/login/completed"
	if reason := s.handleNotification(update, json.RawMessage(`{}`)); reason != DisconnectLifecycleRejected {
		t.Fatalf("idle account notice = %q", reason)
	}
	s.lifecycle.active = true
	for _, test := range []struct {
		method string
		body   string
		want   DisconnectReason
	}{
		{update, `{}`, DisconnectAccountNotice},
		{update, `{"authMode":null,"planType":null}`, DisconnectAccountNotice},
		{update, `{"authMode":"chatgpt","planType":"unknown"}`, DisconnectAccountNotice},
		{update, `{"authMode":"future"}`, DisconnectUnsupportedSchema},
		{update, `{"planType":"private"}`, DisconnectUnsupportedSchema},
		{update, `{"planType":3}`, DisconnectMalformedEnvelope},
		{update, `{"extra":null}`, DisconnectMalformedEnvelope},
		{login, `{"success":true,"loginId":null,"error":null}`, DisconnectAccountNotice},
		{login, `{"success":false}`, DisconnectAccountNotice},
		{login, `{"success":null}`, DisconnectMalformedEnvelope},
		{login, `{}`, DisconnectMalformedEnvelope},
		{login, `{"success":true,"loginId":3}`, DisconnectMalformedEnvelope},
		{login, `{"success":false,"error":{}}`, DisconnectMalformedEnvelope},
	} {
		if got := s.handleNotification(test.method, json.RawMessage(test.body)); got != test.want {
			t.Errorf("%s %s = %q, want %q", test.method, test.body, got, test.want)
		}
	}
}

func TestRemoteStatusKeepsOnlyBoundedProcessLabels(t *testing.T) {
	var activity []TransientActivity
	s := &Supervisor{
		started:        true,
		initialized:    true,
		initialization: InitializationConfig{StableWire: true, ToolProgress: true},
		activitySink: func(value TransientActivity) {
			activity = append(activity, value)
		},
	}
	notify := func(status string) {
		t.Helper()
		raw := json.RawMessage(`{"status":"` + status + `","serverName":"private","installationId":"secret","environmentId":"local"}`)
		if reason := s.handleNotification(remoteControlStatusNotification, raw); reason != "" {
			t.Fatal(reason)
		}
	}
	notify("connecting")
	notify("connected")
	if len(activity) != 0 || len(s.lifecycle.earlyNotifications) != 0 || s.remoteStatus.current != "Connected" {
		t.Fatal("startup should retain only the latest label")
	}
	s.lifecycle.active = true
	if reason := s.flushEarlyNotifications(context.Background()); reason != "" {
		t.Fatal(reason)
	}
	notify("connected")
	notify("errored")
	notify("disabled")
	notify("connecting")
	for range 12 {
		notify("connected")
		notify("connecting")
	}
	expected := []string{
		"Connected", "Connection error", "Disabled", "Connecting",
		"Connected", "Connecting", "Connected", "Connecting", "Further status changes hidden",
	}
	if len(activity) != len(expected) {
		t.Fatalf("unexpected notice count %d", len(activity))
	}
	for i, label := range expected {
		if activity[i] != (TransientActivity{Tool: "Codex remote control · " + label}) {
			t.Fatalf("unexpected projection at %d: %+v", i, activity[i])
		}
	}
}

func TestRemoteStatusRequiresStableProgressAndExactFields(t *testing.T) {
	s := &Supervisor{
		started:     true,
		initialized: true,
		lifecycle:   lifecycleState{active: true},
		activitySink: func(TransientActivity) {
			t.Fatal("unexpected remote status")
		},
	}
	const method = remoteControlStatusNotification
	disabled := json.RawMessage(`{"status":"disabled","serverName":"private","installationId":"private","environmentId":null}`)
	for _, config := range []InitializationConfig{
		{StableWire: true},
		{ToolProgress: true},
		{StableWire: true, ToolProgress: true, inspectionOnly: true},
	} {
		s.initialization = config
		if reason := s.handleNotification(method, disabled); reason == "" {
			t.Fatal("accepted an opted-out notification")
		}
	}
	s.initialization = InitializationConfig{StableWire: true, ToolProgress: true}
	if reason := s.handleNotification(method, disabled); reason != "" {
		t.Fatal(reason)
	}
	for _, raw := range []string{
		`{"status":"connected","serverName":"x"}`,
		`{"status":null,"serverName":"x","installationId":"y"}`,
		`{"status":"connected","serverName":null,"installationId":"y"}`,
		`{"status":"connected","serverName":"x","installationId":"y","environmentId":1}`,
		`{"status":"connected","serverName":"x","installationId":"y","extra":true}`,
		`{"status":"disabled","status":"connected","serverName":"x","installationId":"y"}`,
	} {
		if reason := s.handleNotification(method, json.RawMessage(raw)); reason != DisconnectMalformedEnvelope {
			t.Fatalf("invalid status notice %s: %q", raw, reason)
		}
	}
	unknown := json.RawMessage(`{"status":"private","serverName":"x","installationId":"y"}`)
	if reason := s.handleNotification(method, unknown); reason != DisconnectUnsupportedSchema {
		t.Fatalf("unknown status = %q", reason)
	}
}

func TestSkillsChangedWaitsForAcceptedTurnAndCoalesces(t *testing.T) {
	var activity []TransientActivity
	s := &Supervisor{
		started:        true,
		initialized:    true,
		initialization: InitializationConfig{StableWire: true, ToolProgress: true},
		activitySink: func(value TransientActivity) {
			activity = append(activity, value)
		},
	}
	for _, raw := range []string{"null", "[]", `{"path":"private"}`} {
		if reason := s.handleNotification(skillsChangedNotification, json.RawMessage(raw)); reason != DisconnectMalformedEnvelope {
			t.Fatalf("accepted invalid skill notification %s: %q", raw, reason)
		}
	}
	notify := func() {
		t.Helper()
		if reason := s.handleNotification(skillsChangedNotification, json.RawMessage(`{}`)); reason != "" {
			t.Fatal(reason)
		}
	}
	notify()
	if len(activity) != 0 {
		t.Fatal("published a notice before the turn was accepted")
	}
	s.lifecycle.active = true
	if reason := s.flushEarlyNotifications(context.Background()); reason != "" {
		t.Fatal(reason)
	}
	notify()
	notify()
	if len(activity) != 1 || activity[0].Tool != "Skills changed · Reopen Skills to refresh" {
		t.Fatalf("unexpected activity: %+v", activity)
	}
}

func TestSkillsChangedDuringTurnRequiresStableProgress(t *testing.T) {
	var activity []TransientActivity
	s := &Supervisor{
		started:     true,
		initialized: true,
		lifecycle:   lifecycleState{active: true},
		activitySink: func(value TransientActivity) {
			activity = append(activity, value)
		},
	}
	for _, config := range []InitializationConfig{
		{StableWire: true},
		{ToolProgress: true},
		{StableWire: true, ToolProgress: true, inspectionOnly: true},
	} {
		s.initialization = config
		if reason := s.handleNotification(skillsChangedNotification, json.RawMessage(`{}`)); reason == "" {
			t.Fatal("accepted an opted-out skill notification")
		}
	}
	s.initialization = InitializationConfig{StableWire: true, ToolProgress: true}
	if reason := s.handleNotification(skillsChangedNotification, json.RawMessage(`{}`)); reason != "" {
		t.Fatal(reason)
	}
	if len(activity) != 1 || activity[0].Tool != "Skills changed · Reopen Skills to refresh" {
		t.Fatalf("unexpected live activity: %+v", activity)
	}
}

func TestWindowsSandboxSetupNotices(t *testing.T) {
	var activity []TransientActivity
	s := &Supervisor{
		started:     true,
		initialized: true,
		activitySink: func(value TransientActivity) {
			activity = append(activity, value)
		},
	}
	const success = `{"mode":"unelevated","success":true,"error":null}`
	const failure = `{"mode":"elevated","success":false,"error":"private"}`
	notify := func(body string) DisconnectReason {
		return s.handleNotification(windowsSetupNotification, json.RawMessage(body))
	}
	for _, config := range []InitializationConfig{
		{StableWire: true},
		{ToolProgress: true},
		{StableWire: true, ToolProgress: true, inspectionOnly: true},
	} {
		s.initialization = config
		if notify(success) == "" {
			t.Fatal("accepted a setup notice outside stable chat")
		}
	}
	s.initialization = InitializationConfig{StableWire: true, ToolProgress: true}
	for _, body := range []string{
		`{"mode":"elevated"}`,
		`{"mode":"elevated","success":null}`,
		`{"mode":"elevated","success":"true"}`,
		`{"mode":"elevated","success":true,"success":false}`,
		`{"success":false}`,
		`{"mode":"unelevated","success":false,"error":{}}`,
		`{"mode":"unelevated","success":false,"path":"private"}`,
	} {
		if reason := notify(body); reason != DisconnectMalformedEnvelope {
			t.Fatalf("%s: got %q", body, reason)
		}
	}
	if notify(`{"mode":"future","success":true}`) != DisconnectUnsupportedSchema {
		t.Fatal("accepted an unknown setup mode")
	}
	for _, body := range []string{success, failure, failure} {
		if reason := notify(body); reason != "" {
			t.Fatal(reason)
		}
	}
	if len(activity) != 0 {
		t.Fatal("published setup before thread acceptance")
	}
	s.lifecycle.active = true
	if reason := s.flushEarlyNotifications(context.Background()); reason != "" {
		t.Fatal(reason)
	}
	if len(activity) != 1 || activity[0].Tool != "Codex reported Windows sandbox setup failed · Check readiness" {
		t.Fatalf("expected only the latest startup result: %+v", activity)
	}
	for _, body := range []string{failure, success, `{"mode":"elevated","success":true}`} {
		if reason := notify(body); reason != "" {
			t.Fatal(reason)
		}
	}
	if len(activity) != 2 || activity[1].Tool != "Codex reported Windows sandbox setup succeeded · Check readiness" {
		t.Fatalf("expected one report per outcome: %+v", activity)
	}
}

func TestPassiveConfigurationNotices(t *testing.T) {
	for _, fixture := range []struct {
		method string
		body   string
		want   DisconnectReason
	}{
		{skillsChangedNotification, `{}`, ""},
		{skillsChangedNotification, `{"name":"private"}`, DisconnectMalformedEnvelope},
		{"configWarning", `{"summary":"notice","range":{"start":{"line":1,"column":1},"end":{"line":1,"column":2}}}`, ""},
		{"configWarning", `{"summary":"notice","range":null,"path":null,"details":null}`, ""},
		{"deprecationNotice", `{"summary":"notice","details":null}`, ""},
		{"deprecationNotice", `{"summary":"notice","path":null}`, DisconnectMalformedEnvelope},
		{"configWarning", `{"summary":"notice","details":true}`, DisconnectMalformedEnvelope},
		{"configWarning", `{"summary":"notice","range":{"start":{"line":1,"column":1}}}`, DisconnectMalformedEnvelope},
		{"configWarning", `{"summary":"notice","range":{"start":{"line":-1,"column":1},"end":{"line":1,"column":2}}}`, DisconnectMalformedEnvelope},
		{"configWarning", `{"summary":"notice","summary":"other"}`, DisconnectMalformedEnvelope},
		{"deprecationNotice", `{"details":"missing summary"}`, DisconnectMalformedEnvelope},
	} {
		if got := inspectionPassiveNotice(fixture.method, json.RawMessage(fixture.body)); got != fixture.want {
			t.Errorf("%s: got %q, want %q", fixture.body, got, fixture.want)
		}
	}
}
