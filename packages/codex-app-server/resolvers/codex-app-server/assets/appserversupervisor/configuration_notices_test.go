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
