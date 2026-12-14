package main

import (
	"context"
	"errors"
	"strings"
	"testing"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

func TestSkillSettingRequiresClosedReviewedFrame(t *testing.T) {
	id := "setting-" + strings.Repeat("a", 64)
	frame := `{"v":1,"op":"skill_setting","id":"` + id + `","expected":"Sample · user · Enabled","enabled":false,"confirm_profile":true}`
	message, _, err := decodeInitialFrame([]byte(frame))
	if err != nil || message.skillSetting == nil || message.skillSetting.Enable ||
		message.skillSetting.Expected.ID != id || message.skillSetting.Expected.Text != "Sample · user · Enabled" {
		t.Fatalf("valid request rejected: %v", err)
	}
	for _, change := range [][2]string{
		{`"v":1`, `"v":2`},
		{`"enabled":false,`, ""},
		{`"enabled":false`, `"enabled":null`},
		{`"enabled":false`, `"enabled":true`},
		{`"enabled":false`, `"enabled":true,"enabled":false`},
		{`"enabled":false`, `"Enabled":false`},
		{`"confirm_profile":true`, `"confirm_profile":false`},
		{`"confirm_profile":true`, `"confirm_profile":"true"`},
		{`"confirm_profile":true`, `"confirm_profile":true,"path":"private"`},
		{`"confirm_profile":true`, `"confirm_profile":true,"prompt":"private"`},
		{"setting-", "skill-"},
		{"Sample", `Sample\nOther`},
		{"skill_setting", "inspect"},
		{"skill_setting", "start"},
		{"}", "}{}"},
	} {
		invalid := strings.Replace(frame, change[0], change[1], 1)
		if _, _, err := decodeInitialFrame([]byte(invalid)); err == nil {
			t.Fatalf("accepted invalid setting frame: %s", invalid)
		}
	}
}

func TestSkillSettingOutcomePreservesDispatchUncertainty(t *testing.T) {
	request := appserversupervisor.SkillSettingRequest{
		Expected: appserversupervisor.InspectionOption{ID: "setting-" + strings.Repeat("b", 64)},
		Enable:   true,
	}
	uncertain := errors.Join(context.Canceled, appserversupervisor.ErrSkillSettingUnconfirmed)
	if result := skillSettingResult(request, uncertain, context.Canceled); result.Status != "unknown" {
		t.Fatalf("lost dispatch uncertainty: %+v", result)
	}
	confirmed := errors.Join(appserversupervisor.ErrSkillSettingConfirmed, appserversupervisor.ErrInspectionShutdownUnconfirmed)
	result := skillSettingResult(request, confirmed, context.Canceled)
	if result.Status != "success" || result.ID != request.Expected.ID || result.Text != "enabled" || !result.unconfirmedShutdown {
		t.Fatalf("lost confirmed setting or shutdown failure: %+v", result)
	}
	request.Enable = false
	if result := skillSettingResult(request, nil, nil); result.Text != "disabled" || result.ID != request.Expected.ID {
		t.Fatalf("missing disabled receipt: %+v", result)
	}
	if result := skillSettingResult(request, context.Canceled, context.Canceled); result.Status != "cancelled" {
		t.Fatalf("unexpected pre-write cancellation: %+v", result)
	}
	if result := skillSettingResult(request, appserversupervisor.ErrSkillSettingStale, nil); result.Status != "failure" {
		t.Fatalf("unexpected stale result: %+v", result)
	}
}
