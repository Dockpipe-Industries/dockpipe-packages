package main

import (
	"encoding/json"
	"errors"
	"io"
	"strings"
	"testing"
)

const fixtureFilePath = "docs/résumé notes.md"
const fixtureFilePrompt = "Review café\n\n@" + fixtureFilePath

const fixtureSecondFile = "docs/図.md"
const fixtureFilesPrompt = fixtureFilePrompt + "\n@" + fixtureSecondFile

func verifyFileSpan(raw json.RawMessage, prompt string) error {
	var params struct {
		Input []struct {
			Type     string
			Text     string
			Elements []struct {
				Range struct {
					Start int
					End   int
				} `json:"byteRange"`
				Placeholder string
			} `json:"text_elements"`
		}
	}
	if json.Unmarshal(raw, &params) != nil || len(params.Input) != 1 {
		return errors.New("expected one text input")
	}
	item := params.Input[0]
	paths := []string{fixtureFilePath}
	if prompt == fixtureFilesPrompt {
		paths = append(paths, fixtureSecondFile)
	}
	if item.Type != "text" || item.Text != prompt || len(item.Elements) != len(paths) {
		return errors.New("expected unchanged text with one span per file")
	}
	offset := len("Review café\n\n")
	for i, element := range item.Elements {
		marker := "@" + paths[i]
		if element.Range.Start != offset || element.Range.End != offset+len(marker) || element.Placeholder != marker {
			return errors.New("file span is not the reviewed UTF-8 suffix")
		}
		offset += len(marker) + 1
	}
	return nil
}

func TestFileReferencePreservesTextAndRechecksWorkspace(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	start := map[string]any{
		"v": 1, "op": "start", "state_dir": state, "prompt": fixtureFilePrompt,
		"file_reference": fixtureFilePath, "read_only": true,
	}
	send := func() []outputMessage {
		return scriptedTurnWithInput(t, func(writer io.Writer) error {
			return json.NewEncoder(writer).Encode(start)
		}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	}
	missing := send()
	if len(missing) != 1 || missing[0].Status != "failure" || !strings.Contains(missing[0].Text, "file reference") {
		t.Fatalf("unexpected missing-file outcome: %+v", missing)
	}
	writeWorkspaceFileFixture(t, workspace, fixtureFilePath)
	for _, readOnly := range []bool{true, false} {
		start["read_only"] = readOnly
		messages := send()
		if len(messages) < 3 || messages[0].Thread == "" || messages[len(messages)-1].Status != "success" {
			t.Fatalf("reference turn failed: %+v", messages)
		}
		body, err := json.Marshal(messages)
		if err != nil || strings.Contains(string(body), fixtureFilePath) || strings.Contains(string(body), "fixture-private") {
			t.Fatal("file reference or contents escaped into event metadata")
		}
	}
}

func TestFileReferencesRequireEveryReviewedFile(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	start := map[string]any{
		"v": 1, "op": "start", "state_dir": state, "prompt": fixtureFilesPrompt,
		"file_references": []string{fixtureFilePath, fixtureSecondFile},
	}
	send := func() []outputMessage {
		return scriptedTurnWithInput(t, func(writer io.Writer) error {
			return json.NewEncoder(writer).Encode(start)
		}, func(outputMessage) ([]inputMessage, bool) { return nil, false })
	}
	writeWorkspaceFileFixture(t, workspace, fixtureFilePath)
	missing := send()
	if len(missing) != 1 || missing[0].Status != "failure" || missing[0].Thread != "" {
		t.Fatalf("missing second file should stop dispatch: %+v", missing)
	}
	writeWorkspaceFileFixture(t, workspace, fixtureSecondFile)
	messages := send()
	if len(messages) < 3 || messages[len(messages)-1].Status != "success" {
		t.Fatalf("multiple reference turn failed: %+v", messages)
	}
}

func TestFileReferencesRejectAmbiguousLists(t *testing.T) {
	for _, frame := range []string{
		`{"v":1,"op":"start","prompt":"Read\n\n@a","file_references":["a"]}`,
		`{"v":1,"op":"start","prompt":"Read\n\n@a\n@a","file_references":["a","a"]}`,
		`{"v":1,"op":"start","prompt":"Read\n\n@a\n@b","file_references":["b","a"]}`,
		`{"v":1,"op":"start","prompt":"Read\n\n@a\n@b","file_references":["a","b"],"file_reference":"b"}`,
		`{"v":1,"op":"start","prompt":"Read\n\n@a\n@b","file_references":["a","b"],"skill_ids":null}`,
		`{"v":1,"op":"start","prompt":"Read\n\n@a\n@b\n@c\n@d\n@e","file_references":["a","b","c","d","e"]}`,
	} {
		request, err := decodeMessage([]byte(frame))
		if err != nil {
			continue
		}
		if _, err := request.selectedFiles([]byte(frame)); err == nil || !request.invalidControlPayload() {
			t.Fatalf("accepted ambiguous references %s", frame)
		}
	}
}

func TestFileReferenceRejectsAmbiguousFields(t *testing.T) {
	start := `{"v":1,"op":"start","prompt":"Read\n\n@notes.md","file_reference":`
	for _, suffix := range []string{
		`null}`, `""}`, `"another.md"}`, `"notes.md","image":null}`, `"notes.md","skill_id":null}`,
		`"notes.md","file_reference":"notes.md"}`, `"notes.md","File_Reference":"notes.md"}`,
	} {
		frame := []byte(start + suffix)
		request, err := decodeMessage(frame)
		if err != nil {
			continue
		}
		if _, err := request.selectedFiles(frame); err == nil || !request.invalidControlPayload() {
			t.Fatalf("accepted ambiguous reference %s", frame)
		}
	}
}
