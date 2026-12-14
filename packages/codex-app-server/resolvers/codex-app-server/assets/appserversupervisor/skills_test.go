package appserversupervisor

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

type skillFixtureMetadata struct {
	Name        string `json:"name"`
	Path        string `json:"path"`
	Description any    `json:"description"`
	Scope       string `json:"scope"`
	Enabled     any    `json:"enabled"`
	PluginID    any    `json:"pluginId,omitempty"`
}

type skillFixtureEntry struct {
	Workspace string                 `json:"cwd"`
	Skills    []skillFixtureMetadata `json:"skills"`
	Errors    []map[string]string    `json:"errors"`
}

type skillFixtureResponse struct {
	Data []skillFixtureEntry `json:"data"`
}

func TestInspectSkillChoicesProjectsOnlyUnambiguousEnabledNames(t *testing.T) {
	s, child, scanner := initializedStableLifecycle(t)
	workspace := t.TempDir()
	choice := fixtureSkill(workspace, "Écrire & check", "normal")
	choice.PluginID = json.RawMessage(`null`)
	duplicate := fixtureSkill(workspace, "Duplicate", "first")
	samePath := fixtureSkill(workspace, "First path owner", "same-path")
	shadowed := fixtureSkill(workspace, "Shadowed", "candidate")
	invalidDuplicate := fixtureSkill(workspace, "Shadowed", "broken")
	invalidDuplicate.Description = 27
	disabled := fixtureSkill(workspace, "disabled", "disabled")
	disabled.Enabled = false
	differentName := samePath
	differentName.Name = "Second path owner"
	rows := []skillFixtureMetadata{
		choice, duplicate, fixtureSkill(workspace, "duplicate", "second"), samePath, differentName,
		shadowed, invalidDuplicate, disabled, fixtureSkill(workspace, "bad/name", "slash"),
		fixtureSkill(workspace, "bad\\name", "backslash"), fixtureSkill(workspace, "bad\u202ename", "bidi"),
		fixtureSkill(workspace, "bad\nname", "newline"), fixtureSkill(workspace, strings.Repeat("🍎", 65), "too-long"),
	}

	type result struct {
		options []InspectionOption
		err     error
	}
	completed := make(chan result, 1)
	client := requireLifecycleClient(t, s)
	go func() {
		options, err := s.inspectMetadata(context.Background(), client, workspace, InspectSkillChoices)
		completed <- result{options, err}
	}()
	expectSkillList(t, scanner, 2, workspace)
	writeSkillFixture(t, child, 2, encodeSkillFixture(t, workspace, rows))
	outcome := <-completed
	if outcome.err != nil || len(outcome.options) != 1 {
		t.Fatalf("unexpected skill options: %+v, %v", outcome.options, outcome.err)
	}
	option := outcome.options[0]
	if option.Text != choice.Name || !validSkillID(option.ID) || len(option.Efforts) != 0 {
		t.Fatalf("choice exposed more than an opaque ID and exact display name: %+v", option)
	}
}

func TestSkillChoiceBindsOptionalPluginIdentity(t *testing.T) {
	workspace := t.TempDir()
	metadata := fixtureSkill(workspace, "selected", "provider-skill")
	legacyID := selectedSkillFixtureID(t, workspace, metadata)

	metadata.PluginID = json.RawMessage(`null`)
	if nullID := selectedSkillFixtureID(t, workspace, metadata); nullID != legacyID {
		t.Fatalf("a null plugin ID changed the selection: %q", nullID)
	}
	metadata.PluginID = "first@private-marketplace"
	firstID := selectedSkillFixtureID(t, workspace, metadata)
	metadata.PluginID = "second@private-marketplace"
	secondID := selectedSkillFixtureID(t, workspace, metadata)
	if firstID == legacyID || secondID == firstID || secondID == legacyID {
		t.Fatal("the selection did not distinguish plugin identities")
	}
}

func TestMalformedPluginIdentityDoesNotBecomeOrUnmaskAChoice(t *testing.T) {
	workspace := t.TempDir()
	for _, pluginID := range []any{true, 7, []string{"plugin"}, "bad\x00plugin", strings.Repeat("a", maxSkillPluginIDBytes+1)} {
		valid := fixtureSkill(workspace, "shared name", "valid")
		invalid := fixtureSkill(workspace, "shared name", "invalid")
		invalid.PluginID = pluginID
		malformed := encodeSkillFixture(t, workspace, []skillFixtureMetadata{invalid})
		choices, err := projectSkillChoices(malformed, workspace)
		if err != nil || len(choices) != 0 {
			t.Fatalf("malformed plugin metadata %T became a choice: %+v, %v", pluginID, choices, err)
		}
		payload := encodeSkillFixture(t, workspace, []skillFixtureMetadata{valid, invalid})
		choices, err = projectSkillChoices(payload, workspace)
		if err != nil || len(choices) != 0 {
			t.Fatalf("malformed plugin metadata %T left an ambiguous choice: %+v, %v", pluginID, choices, err)
		}
	}
}

func TestSkillChoicesBoundOptionsAndCheckDuplicateBeyondLimit(t *testing.T) {
	workspace := t.TempDir()
	rows := make([]skillFixtureMetadata, 0, maxInspectionRows+3)
	for index := 0; index < maxInspectionRows+2; index++ {
		name := fmt.Sprintf("skill-%03d", index)
		rows = append(rows, fixtureSkill(workspace, name, name))
	}
	rows = append(rows, fixtureSkill(workspace, rows[0].Name, "late-duplicate"))
	choices, err := projectSkillChoices(encodeSkillFixture(t, workspace, rows), workspace)
	if err != nil || len(choices) != maxInspectionRows || choices[0].input.Name != rows[1].Name {
		t.Fatalf("unexpected bounded choices: %d, %v", len(choices), err)
	}
}

func TestSkillTurnRefreshesSelectionBeforeClaimAndPreservesNativeText(t *testing.T) {
	s, child, scanner, policy, thread := stableSkillThread(t)
	metadata := fixtureSkill(policy.Workspace, "my skill", "private-skill-path")
	selection := selectedSkillFixtureID(t, policy.Workspace, metadata)
	var claims atomic.Int32
	result := make(chan skillStartResult, 1)
	const prompt = "  Preserve my prompt exactly\n\tSecond line  "
	go func() {
		turn, err := s.StartSkillTurnWithClaim(context.Background(), thread, policy, prompt, selection, func() error {
			claims.Add(1)
			return nil
		})
		result <- skillStartResult{turn, err}
	}()
	expectSkillList(t, scanner, 3, policy.Workspace)
	if claims.Load() != 0 || s.TurnStartPending() {
		t.Fatal("the write claim was reached before the refreshed selection")
	}
	writeSkillFixture(t, child, 3, encodeSkillFixture(t, policy.Workspace, []skillFixtureMetadata{metadata}))

	params := requestParams(t, lifecycleRequest(t, scanner, "turn/start", 4))
	expected := []any{
		map[string]any{"type": "text", "text": prompt},
		map[string]any{"type": "skill", "name": metadata.Name, "path": metadata.Path},
	}
	if params["threadId"] != thread.Session.SessionID || !reflect.DeepEqual(params["input"], expected) || claims.Load() != 1 {
		t.Fatalf("turn/start did not carry the exact claimed skill input: %#v", params["input"])
	}
	writeSkillFixture(t, child, 4, json.RawMessage(`{"turn":{"id":"skill-turn","status":"inProgress"}}`))
	started := <-result
	if started.err != nil || started.turn.Correlation.InteractionID != "skill-turn" {
		t.Fatalf("skill turn did not start: %+v", started)
	}
	if event := nextEvent(t, s); event.Summary != "turn_started" {
		t.Fatalf("missing turn start event: %+v", event)
	}
	for _, method := range []string{"item/started", "item/completed"} {
		sendStableFixture(t, child, method, map[string]any{
			"threadId": thread.Session.SessionID, "turnId": "skill-turn",
			"item": map[string]any{"id": "echoed-input", "type": "userMessage", "content": expected},
		})
	}
	for _, summary := range []string{"item_started", "item_completed"} {
		if event := nextEvent(t, s); event.Summary != summary {
			t.Fatalf("unexpected native input echo event: %+v", event)
		}
	}
	audit, err := s.audit.store.Load(context.Background(), s.audit.evidence)
	if err != nil {
		t.Fatal(err)
	}
	for _, private := range []string{"private-skill-path", "Preserve my prompt", selection} {
		if strings.Contains(string(audit), private) {
			t.Fatalf("private skill selection entered the audit: %q", private)
		}
	}
}

func TestSkillBatchUsesOneCatalogInReviewedOrderOrRejectsEveryItem(t *testing.T) {
	for _, test := range []struct {
		name  string
		stale bool
	}{
		{"current", false},
		{"last skill removed", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			s, child, scanner, policy, thread := stableSkillThread(t)
			first := fixtureSkill(policy.Workspace, "first", "first-path")
			second := fixtureSkill(policy.Workspace, "second", "second-path")
			ids := []string{
				selectedSkillFixtureID(t, policy.Workspace, second),
				selectedSkillFixtureID(t, policy.Workspace, first),
			}
			var claims atomic.Int32
			done := make(chan error, 1)
			go func() {
				_, err := s.StartSkillsTurnWithClaim(context.Background(), thread, policy, "text", ids, func() error {
					claims.Add(1)
					return nil
				})
				done <- err
			}()
			expectSkillList(t, scanner, 3, policy.Workspace)
			catalog := []skillFixtureMetadata{first, second}
			if test.stale {
				catalog = catalog[1:]
			}
			writeSkillFixture(t, child, 3, encodeSkillFixture(t, policy.Workspace, catalog))
			if test.stale {
				if !errors.Is(<-done, ErrSkillUnavailable) || claims.Load() != 0 || protocolRequestID(requireLifecycleClient(t, s)) != 3 {
					t.Fatal("partial selection must not claim or dispatch")
				}
				return
			}
			params := requestParams(t, lifecycleRequest(t, scanner, "turn/start", 4))
			expected := []any{
				map[string]any{"type": "text", "text": "text"},
				map[string]any{"type": "skill", "name": second.Name, "path": second.Path},
				map[string]any{"type": "skill", "name": first.Name, "path": first.Path},
			}
			if !reflect.DeepEqual(params["input"], expected) || claims.Load() != 1 {
				t.Fatal("selection order or claim count changed")
			}
			writeSkillFixture(t, child, 4, json.RawMessage(`{"turn":{"id":"skills","status":"inProgress"}}`))
			if err := <-done; err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestSkillTurnRejectsStaleSelectionsWithoutDispatchOrClaim(t *testing.T) {
	for _, name := range []string{
		"wrong response workspace", "foreign selection", "disabled", "changed path",
		"changed scope", "changed description", "changed plugin", "ambiguous name", "discovery error",
	} {
		t.Run(name, func(t *testing.T) {
			s, child, scanner, policy, thread := stableSkillThread(t)
			metadata := fixtureSkill(policy.Workspace, "selected", "original")
			metadata.PluginID = "original@private-marketplace"
			currentWorkspace, selectionWorkspace := policy.Workspace, policy.Workspace
			changes := []skillFixtureMetadata{metadata}
			reportedErrors := []map[string]string{}
			switch name {
			case "wrong response workspace":
				currentWorkspace = t.TempDir()
			case "foreign selection":
				selectionWorkspace = t.TempDir()
			case "disabled":
				changes[0].Enabled = false
			case "changed path":
				changes[0].Path = filepath.Join(policy.Workspace, "changed", "SKILL.md")
			case "changed scope":
				changes[0].Scope = "admin"
			case "changed description":
				changes[0].Description = "Updated description."
			case "changed plugin":
				changes[0].PluginID = "replacement@private-marketplace"
			case "ambiguous name":
				invalid := fixtureSkill(policy.Workspace, metadata.Name, "ambiguous")
				invalid.Enabled = "unknown"
				changes = append(changes, invalid)
			case "discovery error":
				reportedErrors = append(reportedErrors, map[string]string{"path": metadata.Path, "message": "private discovery failure"})
			}
			selection := selectedSkillFixtureID(t, selectionWorkspace, metadata)
			var claimed atomic.Bool
			failure := make(chan error, 1)
			go func() {
				_, err := s.StartSkillTurnWithClaim(context.Background(), thread, policy, "prompt", selection, func() error {
					claimed.Store(true)
					return nil
				})
				failure <- err
			}()
			expectSkillList(t, scanner, 3, policy.Workspace)
			result := skillFixtureResponse{Data: []skillFixtureEntry{{Workspace: currentWorkspace, Skills: changes, Errors: reportedErrors}}}
			writeSkillFixture(t, child, 3, mustEncodeSkillFixture(t, result))
			if err := <-failure; !errors.Is(err, ErrSkillUnavailable) {
				t.Fatalf("stale skill did not fail closed: %v", err)
			}
			if claimed.Load() || s.TurnStartPending() || protocolRequestID(requireLifecycleClient(t, s)) != 3 {
				t.Fatal("a stale skill consumed a claim or dispatched a turn")
			}
		})
	}
}

func TestSkillTurnRevalidatesNativeThreadAfterLookup(t *testing.T) {
	s, child, scanner, policy, thread := stableSkillThread(t)
	metadata := fixtureSkill(policy.Workspace, "selected", "native")
	selection := selectedSkillFixtureID(t, policy.Workspace, metadata)
	var claimed atomic.Bool
	failure := make(chan error, 1)
	go func() {
		_, err := s.StartSkillTurnWithClaim(context.Background(), thread, policy, "prompt", selection, func() error {
			claimed.Store(true)
			return nil
		})
		failure <- err
	}()
	expectSkillList(t, scanner, 3, policy.Workspace)
	s.mu.Lock()
	client := s.client
	s.lifecycle.threadID = "substituted-thread"
	s.mu.Unlock()
	writeSkillFixture(t, child, 3, encodeSkillFixture(t, policy.Workspace, []skillFixtureMetadata{metadata}))
	if err := <-failure; !errors.Is(err, ErrLifecycleRejected) {
		t.Fatalf("changed native thread did not fail closed: %v", err)
	}
	if claimed.Load() || s.TurnStartPending() || protocolRequestID(client) != 3 {
		t.Fatal("a changed native thread consumed a claim or dispatched a turn")
	}
	if event := nextEvent(t, s); event.Summary != string(DisconnectLifecycleRejected) {
		t.Fatalf("unexpected disconnect: %+v", event)
	}
}

type skillStartResult struct {
	turn LifecycleReference
	err  error
}

func stableSkillThread(t *testing.T) (*Supervisor, *fakeChild, *bufio.Scanner, LifecyclePolicy, LifecycleReference) {
	t.Helper()
	s, child, scanner := initializedStableLifecycle(t)
	policy := selectLifecyclePolicyForTest(t, s, PinnedModel, PinnedReasoningEffort, NativePolicySelection{}, CapabilitySelection{})
	thread := startStableFixtureThread(t, s, child, scanner, policy)
	_ = nextEvent(t, s)
	return s, child, scanner, policy, thread
}

func fixtureSkill(root, name, directory string) skillFixtureMetadata {
	return skillFixtureMetadata{
		Name: name, Path: filepath.Join(root, directory, "SKILL.md"),
		Description: "Private fixture description.", Scope: "repo", Enabled: true,
	}
}

func encodeSkillFixture(t *testing.T, workspace string, rows []skillFixtureMetadata) json.RawMessage {
	t.Helper()
	result := skillFixtureResponse{Data: []skillFixtureEntry{{Workspace: workspace, Skills: rows, Errors: []map[string]string{}}}}
	return mustEncodeSkillFixture(t, result)
}

func mustEncodeSkillFixture(t *testing.T, result skillFixtureResponse) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(result)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func selectedSkillFixtureID(t *testing.T, workspace string, row skillFixtureMetadata) string {
	t.Helper()
	choices, err := projectSkillChoices(encodeSkillFixture(t, workspace, []skillFixtureMetadata{row}), workspace)
	if err != nil || len(choices) != 1 {
		t.Fatalf("invalid selected skill fixture: %v", err)
	}
	return choices[0].id
}

func expectSkillList(t *testing.T, scanner *bufio.Scanner, id uint64, workspace string) {
	t.Helper()
	params := requestParams(t, lifecycleRequest(t, scanner, "skills/list", id))
	if !reflect.DeepEqual(params, map[string]any{"cwds": []any{workspace}, "forceReload": true}) {
		t.Fatalf("skills/list did not refresh the exact workspace: %#v", params)
	}
}

func writeSkillFixture(t *testing.T, child *fakeChild, id uint64, raw json.RawMessage) {
	t.Helper()
	if _, err := child.stdoutW.Write([]byte(response(id, string(raw)))); err != nil {
		t.Fatal(err)
	}
}
