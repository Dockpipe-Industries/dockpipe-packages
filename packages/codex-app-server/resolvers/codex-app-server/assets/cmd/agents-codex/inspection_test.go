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
		{section: "models", labels: []string{"fixture-model"}},
		{section: "account", labels: []string{"Signed in to ChatGPT (Plus)"}},
		{section: "usage", labels: []string{"Primary window (300 min) · 75% remaining", "Secondary window · 9% remaining"}},
		{section: "skills", labels: []string{"Fixture Skill · Enabled", qualifiedSkillName + " · Enabled"}},
		{section: "mcp", labels: []string{"-fixture-server · Enabled", "_fixture-unavailable · Disabled"}},
		{section: "plugins", labels: []string{"-leading · Disabled", "_fixture-plugin · Enabled"}},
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
		{section: "models", mode: "auth-request"},
		{section: "usage", mode: "usage-signed-out"},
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
		"models": {"model/list"}, "models-oversized": {"model/list"}, "auth-request": {"model/list"}, "cancel-wait": {"model/list"},
		"account": {"account/read"}, "usage": {"account/read", "account/rateLimits/read"}, "usage-signed-out": {"account/read"},
		"skill_choices": {"skills/list"}, "skills": {"skills/list"}, "mcp": {"config/read"}, "plugins": {"config/read"},
		"threads": {"thread/list"}, "archived_threads": {"thread/list"}, "threads-malformed": {"thread/list"},
		"threads-malformed-cursor": {"thread/list"}, "threads-repeated-cursor": {"thread/list"},
		"thread_messages": {"thread/read", "thread/read"}, "thread-scope-outside": {"thread/read"},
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
	switch request.Method {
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
		model := map[string]any{"id": "fixture-model", "displayName": privateMarker, "supportedReasoningEfforts": []map[string]string{
			{"reasoningEffort": "none"}, {"reasoningEffort": "minimal"}, {"reasoningEffort": "high"},
		}}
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
		if mode != "usage-signed-out" {
			account = map[string]string{"type": "chatgpt", "planType": "plus", "email": privateMarker, "token": privateMarker}
		}
		return map[string]any{"account": account, "requiresOpenaiAuth": true}, nil
	case "account/rateLimits/read":
		return map[string]any{"rateLimits": map[string]any{
			"limitName": privateMarker, "primary": map[string]int{"usedPercent": 25, "windowDurationMins": 300}, "secondary": map[string]int{"usedPercent": 91},
		}}, nil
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
			},
		}}, nil
	default:
		return nil, errors.New("unknown inspection method")
	}
}
