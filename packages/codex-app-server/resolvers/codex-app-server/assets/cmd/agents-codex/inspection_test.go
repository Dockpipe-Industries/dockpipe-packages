package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

const fixtureInspectionMode = "AGENTS_CODEX_FIXTURE_INSPECTION"

var qualifiedSkillName = strings.Repeat("p", 63) + ":" + strings.Repeat("s", 64)

func TestInspectProjectsOnlyAllowedMetadata(t *testing.T) {
	_, unusedState := fakeEnvironment(t)
	cases := []struct {
		section string
		labels  []string
	}{
		{section: "models", labels: []string{"fixture-model · Provider default\nInputs · Text and images"}},
		{section: "mcp_resources", labels: []string{
			"local-example · Resource · Handbook",
			"local-example · Template · Chapter",
		}},
		{section: "mcp_status", labels: []string{
			"local-example · Authentication unsupported · Tools: 1",
			"remote-example · Not signed in · Tools: 0",
		}},
		{section: "hooks", labels: []string{
			"Hooks: 1 · Warnings: 1 · Errors: 0",
			"stop · command · user\nEnabled · Trust: untrusted · Timeout: 600 s",
		}},
		{section: "feature_flags", labels: []string{"fixture_feature · Beta · On (default Off)"}},
		{section: "windows_readiness", labels: []string{"Windows sandbox · Update required"}},
		{section: "permission_profiles", labels: []string{":read-only · Selectable", "team-build · Restricted"}},
		{section: "config_requirements", labels: []string{"Sandbox modes · read-only", "Remote control allowed · No"}},
		{section: "model_provider_capabilities", labels: []string{
			"Image generation · Supported",
			"Namespaced tools · Not supported",
			"Web search · Supported",
		}},
		{section: "account", labels: []string{"Signed in to ChatGPT (Plus)"}},
		{section: "workspace_messages", labels: []string{"Headline · Maintenance", "Announcement · New hours"}},
		{section: "account_tokens", labels: []string{
			"Lifetime tokens · 3456\nPeak daily tokens · 1234\nCurrent streak (days) · 0\nLongest streak (days) · 3\nLongest turn (seconds) · 120",
			"2026-05-30 · 0 tokens\n2026-05-29 · 1234 tokens",
		}},
		{section: "usage", labels: []string{
			"Rate limit reached",
			"Primary window (300 min) · 0% remaining · Reset 2030-01-01 00:00:00 UTC",
			"Secondary window · 9% remaining",
			"Individual spending limit · 37% remaining · Reset 2030-01-01 00:00:00 UTC",
			"Additional quota 1 · Rate limit reached",
			"Additional quota 1 · Primary window · 2% remaining",
		}},
		{section: "skills", labels: []string{"Fixture Skill · Enabled", qualifiedSkillName + " · Enabled"}},
		{section: "mcp", labels: []string{"-fixture-server · Enabled", "_fixture-unavailable · Disabled"}},
		{section: "plugins", labels: []string{
			"-leading · Disabled · Marketplace 1",
			"_fixture-plugin · Enabled · Marketplace 2",
			"_fixture-plugin · Disabled · Marketplace 1",
		}},
	}
	for _, test := range cases {
		t.Run(test.section, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, test.section)
			request := inputMessage{Version: 1, Operation: "inspect", Section: test.section, StateDir: unusedState}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			if len(messages) != len(test.labels)+1 || messages[len(messages)-1].Type != "done" || messages[len(messages)-1].Status != "success" {
				t.Fatalf("unexpected inspection messages: %+v", messages)
			}
			for i, want := range test.labels {
				message := messages[i]
				if message.Type != "option" || message.ID == "" || message.Text != want {
					t.Fatalf("option %d was %+v, want %q", i, message, want)
				}
				if test.section == "models" && !slices.Equal(message.Efforts, []string{"none", "minimal", "high"}) {
					t.Fatalf("unexpected advertised efforts: %v", message.Efforts)
				}
				if test.section != "models" && len(message.Efforts) != 0 {
					t.Fatalf("unexpected reasoning data in %s", test.section)
				}
				encoded, err := json.Marshal(message)
				if err != nil || strings.Contains(string(encoded), "fixture-private") {
					t.Fatalf("private data escaped the %s projection", test.section)
				}
			}
		})
	}
	if _, err := os.Stat(unusedState); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("inspection touched continuation state: %v", err)
	}
}

func TestInspectRejectsPromptAuthAndOverLimitMetadata(t *testing.T) {
	fakeEnvironment(t)
	cases := []struct {
		section string
		mode    string
		prompt  string
	}{
		{section: "models", mode: "forbidden-call", prompt: "unexpected prompt"},
		{section: "invalid", mode: "forbidden-call"},
		{section: "models", mode: "models-oversized"},
		{section: "model_provider_capabilities", mode: "incomplete-capabilities"},
		{section: "models", mode: "auth-request"},
		{section: "usage", mode: "usage-signed-out"},
		{section: "account_tokens", mode: "usage-signed-out"},
		{section: "account_tokens", mode: "usage-api-key"},
		{section: "workspace_messages", mode: "usage-signed-out"},
		{section: "workspace_messages", mode: "usage-api-key"},
	}
	for _, test := range cases {
		t.Run(test.mode+"-"+test.section, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, test.mode)
			request := inputMessage{Version: 1, Operation: "inspect", Section: test.section, Prompt: test.prompt}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "failure", "done")
		})
	}
}

func TestInspectCancelsActiveNativeRead(t *testing.T) {
	fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "cancel-wait")
	marker := filepath.Join(t.TempDir(), "native-read-started")
	t.Setenv("AGENTS_CODEX_FIXTURE_INSPECTION_MARKER", marker)
	input, writer := io.Pipe()
	defer input.Close()
	defer writer.Close()
	result := make(chan outputMessage, 1)
	go func() {
		output := newOutputStream(io.Discard, nil)
		defer output.close()
		result <- run(context.Background(), input, output)
	}()
	encoder := json.NewEncoder(writer)
	if err := encoder.Encode(inputMessage{Version: 1, Operation: "inspect", Section: "models"}); err != nil {
		t.Fatal(err)
	}
	deadline := time.After(3 * time.Second)
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	for {
		if _, err := os.Stat(marker); err == nil {
			break
		}
		select {
		case <-ticker.C:
		case <-deadline:
			t.Fatal("fixture did not reach the native inspection read")
		}
	}
	if err := encoder.Encode(inputMessage{Operation: "cancel"}); err != nil {
		t.Fatal(err)
	}
	select {
	case message := <-result:
		if message.Type != "done" || message.Status != "cancelled" {
			t.Fatalf("unexpected cancellation response: %+v", message)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("inspection did not terminate after the cancellation frame")
	}
}

func runFakeInspection() error {
	mode := os.Getenv(fixtureInspectionMode)
	if mode == "hooks" {
		for _, argument := range os.Args {
			if strings.HasPrefix(argument, "features.hooks=") {
				return errors.New("hook inspection overrode the native hook setting")
			}
		}
		for _, required := range []string{`sandbox_mode="read-only"`, "features.goals=false", "features.plugins=false"} {
			if !slices.Contains(os.Args, required) {
				return errors.New("hook inspection lost a launch restriction")
			}
		}
	} else if !slices.Contains(os.Args, "features.hooks=false") {
		return errors.New("unrelated inspection lost the hook restriction")
	}
	if strings.HasPrefix(mode, "goal-") {
		for _, argument := range os.Args {
			if strings.HasPrefix(argument, "features.goals=") {
				return errors.New("goal inspection overrode the native goal setting")
			}
		}
		if !slices.Contains(os.Args, `sandbox_mode="read-only"`) || !slices.Contains(os.Args, "features.hooks=false") {
			return errors.New("goal inspection lost the ordinary inspection restrictions")
		}
	} else if mode == "thread_messages" && !slices.Contains(os.Args, "features.goals=false") {
		return errors.New("message inspection lost the goal restriction")
	}
	if marker := os.Getenv(fixtureInspectionStartMarker); marker != "" {
		if err := os.WriteFile(marker, nil, 0o600); err != nil {
			return err
		}
	}
	if strings.HasPrefix(mode, "content-search-") {
		return runFakeContentSearch(mode)
	}
	if strings.HasPrefix(mode, "workspace-files-") {
		return runFakeWorkspaceFiles(mode)
	}
	if strings.HasPrefix(mode, "thread-action-") {
		return runFakeThreadAction(strings.TrimPrefix(mode, "thread-action-"))
	}
	wantMethods := map[string][]string{
		"mcp_resources":               {"mcpServerStatus/list"},
		"mcp_status":                  {"mcpServerStatus/list"},
		"hooks":                       {"hooks/list"},
		"feature_flags":               {"experimentalFeature/list"},
		"windows_readiness":           {"windowsSandbox/readiness"},
		"permission_profiles":         {"permissionProfile/list"},
		"config_requirements":         {"configRequirements/read"},
		"model_provider_capabilities": {"modelProvider/capabilities/read"},
		"incomplete-capabilities":     {"modelProvider/capabilities/read"},
		"models":                      {"model/list"}, "models-oversized": {"model/list"}, "auth-request": {"model/list"}, "cancel-wait": {"model/list"},
		"account": {"account/read"}, "usage": {"account/read", "account/rateLimits/read"}, "usage-signed-out": {"account/read"},
		"workspace_messages": {"account/read", "account/workspaceMessages/read"},
		"account_tokens":     {"account/read", "account/usage/read"}, "usage-api-key": {"account/read"},
		"skill_choices": {"skills/list"}, "skills": {"skills/list"}, "mcp": {"config/read"}, "plugins": {"config/read"},
		"threads": {"thread/list"}, "archived_threads": {"thread/list"}, "threads-malformed": {"thread/list"},
		"threads-malformed-cursor": {"thread/list"}, "threads-repeated-cursor": {"thread/list"},
		"thread_messages": {"thread/read", "thread/read"}, "thread-scope-outside": {"thread/read"},
		"goal-ok":              {"thread/read", "thread/goal/get", "thread/read"},
		"goal-empty":           {"thread/read", "thread/goal/get", "thread/read"},
		"goal-wrong-id":        {"thread/read", "thread/goal/get", "thread/read"},
		"goal-moved":           {"thread/read", "thread/goal/get", "thread/read"},
		"goal-outside":         {"thread/read"},
		"thread-history-pages": {"thread/read", "thread/read"}, "thread-history-pages-changed": {"thread/read", "thread/read"},
		"thread-scope-alias": {"thread/read"}, "thread-scope-changed": {"thread/read", "thread/read"},
		"thread-cwd-changed":   {"thread/read", "thread/read"},
		"thread-message-alias": {"thread/read", "thread/read"}, "thread-history-oversized": {"thread/read", "thread/read"},
	}
	sequence, ok := wantMethods[mode]
	if !ok {
		return errors.New("unexpected inspection process launch")
	}
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	var request fakeRequest
	if err := decoder.Decode(&request); err != nil || request.Method != "initialize" {
		return errors.New("expected initialize")
	}
	const privateMarker = "fixture-private-do-not-project"
	identity := map[string]string{"userAgent": "codex/0.144.1", "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"}
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: identity}); err != nil {
		return err
	}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialized" {
		return errors.New("expected initialized")
	}
	for _, method := range sequence {
		request = fakeRequest{}
		if err := decoder.Decode(&request); err != nil || request.Method != method {
			return errors.New("unexpected inspection RPC")
		}
		response, err := fakeInspectionReply(request, mode, privateMarker)
		if err != nil {
			return err
		}
		if mode == "cancel-wait" {
			if err := os.WriteFile(os.Getenv("AGENTS_CODEX_FIXTURE_INSPECTION_MARKER"), nil, 0o600); err != nil {
				return err
			}
			break
		}
		if mode == "auth-request" {
			id := uint64(0)
			return encoder.Encode(fakeEnvelope{ID: &id, Method: "account/chatgptAuthTokens/refresh", Params: map[string]string{"reason": "unauthorized"}})
		}
		if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: response}); err != nil {
			return err
		}
	}
	if err := decoder.Decode(&request); !errors.Is(err, io.EOF) {
		if marker := os.Getenv(fixtureInspectionExtraRPC); marker != "" {
			if writeErr := os.WriteFile(marker, nil, 0o600); writeErr != nil {
				return writeErr
			}
		}
		return errors.New("inspection dispatched an extra request")
	}
	return nil
}

func fakeInspectionReply(request fakeRequest, mode, privateMarker string) (any, error) {
	if strings.HasPrefix(mode, "goal-") {
		return fakeGoalReply(request, mode, privateMarker)
	}
	switch request.Method {
	case "mcpServerStatus/list":
		detail := "toolsAndAuthOnly"
		if mode == "mcp_resources" {
			detail = "full"
		}
		var params map[string]any
		if json.Unmarshal(request.Params, &params) != nil || len(params) != 2 ||
			params["detail"] != detail || params["limit"] != float64(64) {
			return nil, errors.New("unexpected MCP status request")
		}
		return map[string]any{"data": []any{
			map[string]any{
				"name": "local-example", "authStatus": "unsupported",
				"tools":             map[string]any{privateMarker: map[string]string{"description": privateMarker}},
				"resources":         []any{map[string]string{"name": "Handbook", "uri": privateMarker, "description": privateMarker}},
				"resourceTemplates": []any{map[string]string{"name": "Chapter", "uriTemplate": privateMarker}},
				"serverInfo":        map[string]string{"name": privateMarker},
			},
			map[string]any{
				"name": "remote-example", "authStatus": "notLoggedIn",
				"tools": map[string]any{}, "resources": []any{}, "resourceTemplates": []any{},
			},
		}}, nil
	case "hooks/list":
		workspace, err := os.Getwd()
		var params map[string][]string
		if err != nil || json.Unmarshal(request.Params, &params) != nil || len(params) != 1 ||
			!slices.Equal(params["cwds"], []string{workspace}) {
			return nil, errors.New("unexpected hook workspace")
		}
		hook := map[string]any{
			"eventName": "stop", "handlerType": "command", "source": "user", "enabled": true,
			"trustStatus": "untrusted", "isManaged": false, "timeoutSec": 600,
			"command": privateMarker, "sourcePath": privateMarker, "key": privateMarker,
		}
		return map[string]any{"data": []any{map[string]any{
			"cwd": workspace, "hooks": []any{hook}, "warnings": []string{privateMarker}, "errors": []any{},
		}}}, nil
	case "experimentalFeature/list":
		var params map[string]int
		if json.Unmarshal(request.Params, &params) != nil || len(params) != 1 || params["limit"] != 256 {
			return nil, errors.New("unexpected feature list parameters")
		}
		return map[string]any{"data": []any{
			map[string]any{
				"name": "fixture_feature", "stage": "beta", "enabled": true, "defaultEnabled": false,
				"announcement": privateMarker, "description": privateMarker, "displayName": privateMarker,
			},
		}}, nil
	case "permissionProfile/list":
		workspace, err := os.Getwd()
		var params struct {
			Cwd   string `json:"cwd"`
			Limit int    `json:"limit"`
		}
		decoder := json.NewDecoder(strings.NewReader(string(request.Params)))
		decoder.DisallowUnknownFields()
		if err != nil || decoder.Decode(&params) != nil || params.Cwd != workspace || params.Limit != 64 {
			return nil, errors.New("unexpected permission profile parameters")
		}
		return map[string]any{"data": []any{
			map[string]any{"id": ":read-only", "allowed": true, "description": privateMarker},
			map[string]any{"id": "team-build", "allowed": false},
		}}, nil
	case "windowsSandbox/readiness":
		if len(request.Params) != 0 && string(request.Params) != "null" {
			return nil, errors.New("expected no Windows readiness parameters")
		}
		return map[string]any{"status": "updateRequired", "diagnostic": privateMarker}, nil
	case "configRequirements/read":
		if len(request.Params) != 0 && string(request.Params) != "null" {
			return nil, errors.New("expected no config requirements parameters")
		}
		return map[string]any{"requirements": map[string]any{
			"defaultPermissions":  privateMarker,
			"allowedSandboxModes": []string{"read-only"},
			"allowRemoteControl":  false,
		}}, nil
	case "modelProvider/capabilities/read":
		if string(request.Params) != "{}" {
			return nil, errors.New("unexpected model provider parameters")
		}
		result := map[string]any{
			"imageGeneration": true,
			"namespaceTools":  false,
			"webSearch":       true,
			"unrelated":       privateMarker,
		}
		if mode == "incomplete-capabilities" {
			delete(result, "namespaceTools")
		}
		return result, nil
	case "thread/list", "thread/read":
		return fakeInspectionThreadReply(request, mode, privateMarker)
	case "model/list":
		var params struct {
			Limit         int  `json:"limit"`
			IncludeHidden bool `json:"includeHidden"`
		}
		if json.Unmarshal(request.Params, &params) != nil || params.Limit <= 0 || params.Limit > 64 || params.IncludeHidden {
			return nil, errors.New("unexpected model list request")
		}
		model := map[string]any{
			"id":              "fixture-model",
			"displayName":     privateMarker,
			"isDefault":       true,
			"inputModalities": []string{"image", "text"},
			"supportedReasoningEfforts": []map[string]string{
				{"reasoningEffort": "none"}, {"reasoningEffort": "minimal"}, {"reasoningEffort": "high"},
			},
		}
		models := []map[string]any{model}
		if mode == "models-oversized" {
			models = make([]map[string]any, 65)
			for i := range models {
				models[i] = model
			}
		}
		return map[string]any{"data": models}, nil
	case "account/read":
		var params struct {
			RefreshToken *bool `json:"refreshToken"`
		}
		if json.Unmarshal(request.Params, &params) != nil || params.RefreshToken == nil || *params.RefreshToken {
			return nil, errors.New("inspection requested token refresh")
		}
		var account any
		if mode == "usage-api-key" {
			account = map[string]string{"type": "apiKey"}
		} else if mode != "usage-signed-out" {
			account = map[string]string{"type": "chatgpt", "planType": "plus", "email": privateMarker, "token": privateMarker}
		}
		return map[string]any{"account": account, "requiresOpenaiAuth": true}, nil
	case "account/workspaceMessages/read":
		if len(request.Params) != 0 && string(request.Params) != "null" {
			return nil, errors.New("expected workspace messages read without parameters")
		}
		return map[string]any{
			"featureEnabled": true,
			"messages": []map[string]any{
				{"messageId": privateMarker, "messageType": "headline", "messageBody": "Maintenance", "author": privateMarker},
				{"messageId": "old", "messageType": "unknown", "messageBody": privateMarker, "archivedAt": 0},
				{"messageId": "new", "messageType": "announcement", "messageBody": "New hours"},
			},
		}, nil
	case "account/usage/read":
		if len(request.Params) != 0 && string(request.Params) != "null" {
			return nil, errors.New("expected account usage read without parameters")
		}
		return map[string]any{
			"summary": map[string]any{
				"lifetimeTokens":        3456,
				"peakDailyTokens":       1234,
				"currentStreakDays":     0,
				"longestStreakDays":     3,
				"longestRunningTurnSec": 120,
				"email":                 privateMarker,
			},
			"dailyUsageBuckets": []map[string]any{
				{"startDate": "2026-05-29", "tokens": 1234, "account": privateMarker},
				{"startDate": "2026-05-30", "tokens": 0},
			},
		}, nil
	case "account/rateLimits/read":
		standard := map[string]any{
			"limitName":            privateMarker,
			"rateLimitReachedType": "rate_limit_reached",
			"primary":              map[string]int{"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1893456000},
			"secondary":            map[string]int{"usedPercent": 91},
			"individualLimit": map[string]any{
				"limit": privateMarker, "used": privateMarker,
				"remainingPercent": 37, "resetsAt": 1893456000,
			},
		}
		return map[string]any{
			"rateLimits": standard,
			"rateLimitsByLimitId": map[string]any{
				"codex": standard,
				privateMarker: map[string]any{
					"limitId":              privateMarker,
					"limitName":            privateMarker,
					"rateLimitReachedType": "rate_limit_reached",
					"primary":              map[string]int{"usedPercent": 98},
				},
			},
		}, nil
	case "skills/list":
		if mode == "skill_choices" {
			return fixtureSkillReply(request)
		}
		var params struct {
			Cwds        []string `json:"cwds"`
			ForceReload bool     `json:"forceReload"`
		}
		if json.Unmarshal(request.Params, &params) != nil || len(params.Cwds) != 1 || params.ForceReload {
			return nil, errors.New("unexpected skill scope")
		}
		skill := map[string]any{"name": "Fixture Skill", "enabled": true, "path": privateMarker, "description": privateMarker}
		namespaced := map[string]any{"name": qualifiedSkillName, "enabled": true, "path": privateMarker}
		return map[string]any{"data": []any{map[string]any{"cwd": params.Cwds[0], "skills": []any{skill, namespaced}}}}, nil
	case "config/read":
		var params struct {
			Cwd           string `json:"cwd"`
			IncludeLayers bool   `json:"includeLayers"`
		}
		if json.Unmarshal(request.Params, &params) != nil || params.Cwd == "" || params.IncludeLayers {
			return nil, errors.New("inspection requested unneeded config layers")
		}
		return map[string]any{"config": map[string]any{
			"mcp_servers": map[string]any{
				"-fixture-server": map[string]any{"url": privateMarker}, "_fixture-unavailable": map[string]any{"enabled": false, "command": privateMarker},
			},
			"plugins": map[string]any{
				"_fixture-plugin@-fixture-private-marketplace": map[string]any{"enabled": true, "path": privateMarker},
				"-leading@_fixture-private-marketplace":        map[string]any{"enabled": false},
				"_fixture-plugin@_fixture-private-marketplace": map[string]any{"enabled": false},
			},
		}}, nil
	default:
		return nil, errors.New("unknown inspection method")
	}
}
