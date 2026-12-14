package main

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const fixtureSkillPrompt = "Use the selected skill."
const fixtureSkillName = "fixture-skill"
const fixtureSkillChange = "AGENTS_CODEX_FIXTURE_SKILL_CHANGE"

func fixtureSkillPath(workspace string) string {
	return filepath.Join(workspace, ".agents", "skills", fixtureSkillName, "SKILL.md")
}

func fixtureSkillReply(request fakeRequest) (any, error) {
	var params struct {
		Cwds   []string `json:"cwds"`
		Reload bool     `json:"forceReload"`
	}
	if json.Unmarshal(request.Params, &params) != nil || len(params.Cwds) != 1 || !params.Reload {
		return nil, errors.New("expected fresh workspace skill discovery")
	}
	workspace := params.Cwds[0]
	skill := map[string]any{
		"name": fixtureSkillName, "description": "fixture-private", "path": fixtureSkillPath(workspace),
		"scope": "repo", "enabled": true,
	}
	switch os.Getenv(fixtureSkillChange) {
	case "disabled":
		skill["enabled"] = false
	case "replaced":
		skill["description"] = "changed"
	}
	return map[string]any{"data": []any{map[string]any{
		"cwd": workspace, "skills": []any{skill}, "errors": []any{},
	}}}, nil
}

func TestSkillSelectionOnlyAcceptsClosedStartFrame(t *testing.T) {
	key := `"skill-` + strings.Repeat("b", 64) + `"`
	start := `{"v":1,"op":"start","prompt":"Hi","skill_id":`
	for _, line := range []string{
		start + `null}`, start + `""}`, start + `"../SKILL.md"}`, start + `true}`,
		start + key + `,"skill_id":` + key + `}`, start + key + `,"Skill_ID":` + key + `}`,
		start + key + `,"terminal_output":false}`, start + key + `,"image":null}`,
		start + key + `,"review":{}}`, start + key + `,"images":[]}`, start + key + `,"read_only":null}`,
		`{"op":"inspect","skill_id":` + key + `}`, `{"op":"cancel","skill_id":` + key + `}`,
	} {
		message, err := decodeMessage([]byte(line))
		if err != nil {
			continue
		}
		if _, err := message.selectedSkills([]byte(line)); err == nil || !message.invalidControlPayload() {
			t.Fatalf("accepted invalid skill frame %s", line)
		}
	}
}

func TestSkillListFrameRequiresDistinctOpaqueIDs(t *testing.T) {
	first := "skill-" + strings.Repeat("a", 64)
	second := "skill-" + strings.Repeat("b", 64)
	raw, _ := json.Marshal([]string{second, first})
	prefix := `{"v":1,"op":"start","prompt":"Hi","skill_ids":`
	line := []byte(prefix + string(raw) + "}")
	message, err := decodeMessage(line)
	if err != nil {
		t.Fatal(err)
	}
	selected, err := message.selectedSkills(line)
	if err != nil || len(selected) != 2 || selected[0] != second || selected[1] != first {
		t.Fatal("lost ordered skill list")
	}
	for _, suffix := range []string{
		`null}`, `[]}`, `["` + first + `"]}`, `["` + first + `","` + first + `"]}`,
		`["` + first + `","../path"]}`, string(raw) + `,"skill_id":"` + first + `"}`,
		string(raw) + `,"skill_ids":` + string(raw) + `}`, string(raw) + `,"images":[]}`,
		string(raw) + `,"terminal_output":true}`, string(raw) + `,"file_reference":"path"}`,
	} {
		line := []byte(prefix + suffix)
		message, err := decodeMessage(line)
		if err != nil {
			continue
		}
		if _, err := message.selectedSkills(line); err == nil || !message.invalidControlPayload() {
			t.Fatal("invalid skill list accepted")
		}
	}
}

func TestSkillSelectionRevalidatesBeforeBindingAndConsumingContinuation(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv(fixtureInspectionMode, "skill_choices")
	t.Setenv(fixtureSkillChange, "")
	options := scriptedTurn(t, inputMessage{Version: 1, Operation: "inspect", Section: "skill_choices"}, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if len(options) != 2 || options[0].Text != fixtureSkillName || !skillIdentifier.MatchString(options[0].ID) || options[1].Status != "success" {
		t.Fatalf("unexpected choices: %+v", options)
	}
	t.Setenv(fixtureInspectionMode, "")
	request := map[string]any{
		"v": 1, "op": "start", "prompt": fixtureSkillPrompt, "skill_id": options[0].ID, "state_dir": state,
	}
	send := func(change string) []outputMessage {
		t.Helper()
		t.Setenv(fixtureSkillChange, change)
		messages := scriptedTurnWithInput(t, func(writer io.Writer) error {
			return json.NewEncoder(writer).Encode(request)
		}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
		encoded, err := json.Marshal(messages)
		if err != nil || strings.Contains(string(encoded), "SKILL.md") || strings.Contains(string(encoded), "fixture-private") {
			t.Fatal("skill metadata was exposed")
		}
		return messages
	}
	for _, change := range []string{"disabled", "replaced"} {
		messages := send(change)
		if len(messages) != 1 || messages[0].Status != "failure" || !strings.Contains(messages[0].Text, "skill") {
			t.Fatalf("changed skill published a thread or failed without guidance: %+v", messages)
		}
		messages = send("")
		if len(messages) < 3 || messages[0].Thread != "thread-fixture" || messages[len(messages)-1].Status != "success" {
			t.Fatalf("skill turn did not complete: %+v", messages)
		}
		request["thread"] = messages[0].Thread
	}
}
