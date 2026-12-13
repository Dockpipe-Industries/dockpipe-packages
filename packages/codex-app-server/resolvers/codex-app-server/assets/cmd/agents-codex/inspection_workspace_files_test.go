package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func writeWorkspaceFileFixture(t *testing.T, workspace, relative string) {
	t.Helper()
	path := filepath.Join(workspace, filepath.FromSlash(relative))
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("fixture-private-file-content\n"), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestInspectWorkspaceFilesProjectsOnlyRankedRelativePaths(t *testing.T) {
	workspace, state := fakeEnvironment(t)
	writeWorkspaceFileFixture(t, workspace, "src/example-test.py")
	writeWorkspaceFileFixture(t, workspace, "README.md")
	t.Setenv(fixtureInspectionMode, "workspace-files-basic")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example"), StateDir: state}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "option", "option", "done")
	if messages[0].ID != "file-1" || messages[0].Text != "src/example-test.py" || messages[1].ID != "file-2" || messages[1].Text != "README.md" {
		t.Fatalf("file metadata was not projected as dense ranked paths: %+v", messages[:2])
	}
	assertThreadInspectionProjection(t, messages[:2])
	for _, message := range messages[:2] {
		if filepath.IsAbs(message.Text) || strings.Contains(message.Text, "\\") || strings.Contains(message.Text, workspace) {
			t.Fatal("workspace file lookup exposed an absolute or native-separated path")
		}
	}
	data, err := os.ReadFile(filepath.Join(workspace, "src", "example-test.py"))
	if err != nil || string(data) != "fixture-private-file-content\n" {
		t.Fatal("file lookup changed the file contents")
	}
	entries, err := os.ReadDir(workspace)
	if err != nil || len(entries) != 2 || entries[0].Name() != "README.md" || entries[1].Name() != "src" {
		t.Fatal("file lookup wrote workspace state")
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("file lookup opened continuation state: %v", err)
	}
}

func TestInspectWorkspaceFilesSkipsLinkedCandidates(t *testing.T) {
	workspace, _ := fakeEnvironment(t)
	writeWorkspaceFileFixture(t, workspace, "src/example-test.py")
	writeWorkspaceFileFixture(t, workspace, "README.md")
	outside := filepath.Join(t.TempDir(), "outside-private.txt")
	if err := os.WriteFile(outside, []byte("outside content"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(workspace, "linked-file")); err != nil {
		t.Skipf("symlink fixture unavailable: %v", err)
	}
	t.Setenv(fixtureInspectionMode, "workspace-files-linked")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example")}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "option", "option", "done")
	if messages[0].Text != "src/example-test.py" || messages[1].Text != "README.md" {
		t.Fatal("linked or missing file candidates reached the projection")
	}
}

func TestInspectWorkspaceFilesCapsNativeRankedResults(t *testing.T) {
	workspace, _ := fakeEnvironment(t)
	for index := 0; index < 70; index++ {
		writeWorkspaceFileFixture(t, workspace, fmt.Sprintf("ranked/file-%02d.txt", index))
	}
	t.Setenv(fixtureInspectionMode, "workspace-files-many")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example")}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	if len(messages) != 65 || messages[64].Type != "done" || messages[64].Status != "success" {
		t.Fatalf("file search did not cap the ranked file rows: %d events", len(messages))
	}
	for index, message := range messages[:64] {
		if message.ID != fmt.Sprintf("file-%d", index+1) || message.Text != fmt.Sprintf("ranked/file-%02d.txt", index) {
			t.Fatal("file rank or dense row identities changed")
		}
	}
	assertThreadInspectionProjection(t, messages[:64])
}

func unsupportedWorkspaceFileNames() []string {
	names := []string{"direction\u202efile.md", "line\u2028break.md"}
	if runtime.GOOS != "windows" {
		names = append(names, "draft:note.md", "literal\\separator.md", "control\x01.md")
	}
	return names
}

func TestInspectWorkspaceFilesKeepsSiblingsWithUnsupportedLocalNames(t *testing.T) {
	workspace, _ := fakeEnvironment(t)
	writeWorkspaceFileFixture(t, workspace, "src/example-test.py")
	writeWorkspaceFileFixture(t, workspace, "README.md")
	for _, name := range unsupportedWorkspaceFileNames() {
		writeWorkspaceFileFixture(t, workspace, name)
	}
	t.Setenv(fixtureInspectionMode, "workspace-files-unsupported")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example")}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "option", "option", "done")
	if messages[0].ID != "file-1" || messages[0].Text != "src/example-test.py" ||
		messages[1].ID != "file-2" || messages[1].Text != "README.md" {
		t.Fatalf("unsupported local filenames affected the ranked results: %+v", messages[:2])
	}
}

func TestInspectWorkspaceFilesRejectsForeignOrMalformedMetadata(t *testing.T) {
	workspace, _ := fakeEnvironment(t)
	writeWorkspaceFileFixture(t, workspace, "src/example-test.py")
	for _, mode := range []string{"foreign-root", "outside-path", "absolute-path", "malformed-name", "unsupported-traversal", "unknown-type", "negative-score"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv(fixtureInspectionMode, "workspace-files-"+mode)
			request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example")}
			messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
			checkEvents(t, messages, "failure", "done")
		})
	}
}

func TestInspectWorkspaceFilesRequiresQueryAndRejectsThreadOrCursorBeforeLaunch(t *testing.T) {
	_, _ = fakeEnvironment(t)
	marker := filepath.Join(t.TempDir(), "launched")
	t.Setenv(fixtureInspectionStartMarker, marker)
	t.Setenv(fixtureInspectionMode, "workspace-files-forbidden")
	requests := []inputMessage{
		{Version: 1, Operation: "inspect", Section: "workspace_files"},
		{Version: 1, Operation: "inspect", Section: "workspace_files", Search: json.RawMessage(`null`)},
		{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example"), Thread: "thread"},
		{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, "example"), Cursor: contentSearchJSON(t, "opaque")},
	}
	for _, query := range []string{"", "  ", "line\nline", "direction\u200emark", strings.Repeat("é", 129)} {
		requests = append(requests, inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, query)})
	}
	for _, request := range requests {
		messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
		checkEvents(t, messages, "failure", "done")
	}
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("invalid file lookup launched native inspection")
	}
}

func TestInspectWorkspaceFilesAcceptsFullUTF8QueryBudget(t *testing.T) {
	workspace, _ := fakeEnvironment(t)
	writeWorkspaceFileFixture(t, workspace, "src/example-test.py")
	writeWorkspaceFileFixture(t, workspace, "README.md")
	t.Setenv(fixtureInspectionMode, "workspace-files-unicode")
	request := inputMessage{Version: 1, Operation: "inspect", Section: "workspace_files", Search: contentSearchJSON(t, strings.Repeat("é", 128))}
	messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
	checkEvents(t, messages, "success", "option", "option", "done")
}

func runFakeWorkspaceFiles(mode string) error {
	decoder := json.NewDecoder(os.Stdin)
	encoder := json.NewEncoder(os.Stdout)
	request := fakeRequest{}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialize" {
		return errors.New("file lookup expected initialize")
	}
	identity := map[string]string{"userAgent": "codex/0.144.1", "codexHome": "/fixture", "platformFamily": "unix", "platformOs": "linux"}
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: identity}); err != nil {
		return err
	}
	if err := decoder.Decode(&request); err != nil || request.Method != "initialized" {
		return errors.New("file lookup expected initialized")
	}
	request = fakeRequest{}
	if err := decoder.Decode(&request); err != nil || request.Method != "fuzzyFileSearch" {
		return errors.New("file lookup dispatched a content or unrelated native request")
	}
	var params struct {
		Query string   `json:"query"`
		Roots []string `json:"roots"`
	}
	paramDecoder := json.NewDecoder(strings.NewReader(string(request.Params)))
	paramDecoder.DisallowUnknownFields()
	workspace, err := os.Getwd()
	if err != nil {
		return err
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return err
	}
	query := "example"
	if mode == "workspace-files-unicode" {
		query = strings.Repeat("é", 128)
	}
	if paramDecoder.Decode(&params) != nil || params.Query != query || len(params.Roots) != 1 || params.Roots[0] != workspace {
		return errors.New("file lookup widened the native query roots")
	}
	files := workspaceFileRows(workspace, mode)
	if err := encoder.Encode(fakeEnvelope{ID: &request.ID, Result: map[string]any{"files": files}}); err != nil {
		return err
	}
	request = fakeRequest{}
	if err := decoder.Decode(&request); !errors.Is(err, io.EOF) {
		return errors.New("file lookup dispatched an extra native read or write")
	}
	return nil
}

func workspaceFileRow(workspace, path, kind string, score int) map[string]any {
	return map[string]any{
		"root": workspace, "path": path, "match_type": kind,
		"file_name": filepath.Base(path), "score": score, "indices": []int{5, 12},
	}
}

func workspaceFileRows(workspace, mode string) []any {
	first := workspaceFileRow(workspace, filepath.Join("src", "example-test.py"), "file", 65)
	switch mode {
	case "workspace-files-many":
		rows := []any{workspaceFileRow(workspace, "ranked", "directory", 1000)}
		for index := 0; index < 70; index++ {
			rows = append(rows, workspaceFileRow(workspace, filepath.Join("ranked", fmt.Sprintf("file-%02d.txt", index)), "file", 100-index))
		}
		return rows
	case "workspace-files-foreign-root":
		first["root"] = filepath.Dir(workspace)
	case "workspace-files-outside-path":
		first["path"] = filepath.Join("..", "outside-private.txt")
	case "workspace-files-absolute-path":
		first["path"] = filepath.Join(filepath.Dir(workspace), "outside-private.txt")
	case "workspace-files-malformed-name":
		first["path"] = "src/bad\nname"
	case "workspace-files-unsupported-traversal":
		first = workspaceFileRow(workspace, "../outside:private.txt", "file", 80)
	case "workspace-files-unsupported":
		rows := []any{first}
		for index, name := range unsupportedWorkspaceFileNames() {
			rows = append(rows, workspaceFileRow(workspace, name, "file", 64-index))
		}
		return append(rows, workspaceFileRow(workspace, "README.md", "file", 50))
	case "workspace-files-unknown-type":
		first["match_type"] = "device"
	case "workspace-files-negative-score":
		first["score"] = -1
	default:
		return []any{
			workspaceFileRow(workspace, "src", "directory", 100),
			workspaceFileRow(workspace, "missing-file", "file", 90),
			workspaceFileRow(workspace, "linked-file", "file", 85),
			first,
			workspaceFileRow(workspace, filepath.Join("src", "example-test.py"), "file", 64),
			workspaceFileRow(workspace, "README.md", "file", 60),
		}
	}
	return []any{first}
}
