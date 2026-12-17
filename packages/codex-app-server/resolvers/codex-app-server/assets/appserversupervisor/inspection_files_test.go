package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
)

type workspaceFileFixture struct {
	Root     string `json:"root"`
	Path     string `json:"path"`
	FileName string `json:"file_name"`
	Type     string `json:"match_type"`
	Score    uint32 `json:"score"`
	Indices  []int  `json:"indices"`
}

func TestWorkspaceFileSearchKeepsOnlyRankedUniqueFiles(t *testing.T) {
	workspace := t.TempDir()
	folder := filepath.Join(workspace, "folder")
	if err := os.Mkdir(folder, 0o700); err != nil {
		t.Fatal(err)
	}
	rows := []workspaceFileFixture{
		{Root: workspace, Path: "folder", FileName: "folder", Type: "directory"},
		{Root: workspace, Path: "missing.txt", FileName: "missing.txt", Type: "file"},
	}
	var expected []InspectionOption
	for index := 0; index < maxInspectionRows+8; index++ {
		name := fmt.Sprintf("fixture-文-%d.txt", index)
		relativePath := filepath.Join("folder", name)
		if err := os.WriteFile(filepath.Join(workspace, relativePath), nil, 0o600); err != nil {
			t.Fatal(err)
		}
		row := workspaceFileFixture{
			Root: workspace, Path: relativePath, FileName: name, Type: "file",
			Score: uint32(index), Indices: []int{1, 4},
		}
		rows = append(rows, row)
		if index == 0 {
			rows = append(rows, row)
		}
		if index < maxInspectionRows {
			expected = append(expected, InspectionOption{
				ID: fmt.Sprintf("file-%d", index+1), Text: filepath.ToSlash(relativePath),
			})
		}
	}
	options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, rows), workspace)
	if err != nil || !slices.EqualFunc(options, expected, func(actual, expected InspectionOption) bool {
		return actual.ID == expected.ID && actual.Text == expected.Text && len(actual.Efforts) == 0
	}) {
		t.Fatalf("ranked metadata projection changed: got %d options, error %v", len(options), err)
	}

	rows = append(rows, workspaceFileFixture{Root: t.TempDir(), Path: "outside", FileName: "outside", Type: "file"})
	if options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, rows), workspace); err == nil || options != nil {
		t.Fatal("projection published a partial page after encountering a foreign root past the cutoff")
	}
}

func TestWorkspaceFileSearchSkipsRuntimeStateBeforeRanking(t *testing.T) {
	workspace := t.TempDir()
	paths := []string{
		"bin/.dockpipe/internal/cache/tarball/package/notes.md",
		"bin/.dockpipe/sessions/other/workspace/notes.md",
		"bin/.dockpipe/runs/output.txt",
		"docs/notes.md",
		"bin/.dockpipe-example/notes.md",
		"examples/bin/.dockpipe/template.md",
	}
	var rows []workspaceFileFixture
	for _, name := range paths {
		local := filepath.Join(workspace, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(local), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(local, nil, 0o600); err != nil {
			t.Fatal(err)
		}
		rows = append(rows, workspaceFileFixture{
			Root: workspace, Path: filepath.FromSlash(name), FileName: filepath.Base(local), Type: "file",
		})
	}
	options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, rows), workspace)
	if err != nil || len(options) != 3 {
		t.Fatalf("unexpected workspace matches: %+v, %v", options, err)
	}
	for index, expected := range paths[3:] {
		if options[index].ID != fmt.Sprintf("file-%d", index+1) || options[index].Text != expected {
			t.Fatalf("unexpected visible result at %d: %+v", index, options[index])
		}
	}
}

func TestWorkspaceFileSearchSkipsLinksAndNonregularFiles(t *testing.T) {
	workspace := t.TempDir()
	outside := t.TempDir()
	if err := os.WriteFile(filepath.Join(outside, "private.txt"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(workspace, "linked-folder")); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("directory symlinks are unavailable: %v", err)
		}
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(outside, "private.txt"), filepath.Join(workspace, "linked.txt")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(workspace, "not-a-file"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(workspace, "regular"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	rows := []workspaceFileFixture{
		{Root: workspace, Path: "linked-folder/private.txt", FileName: "private.txt", Type: "file"},
		{Root: workspace, Path: "linked.txt", FileName: "linked.txt", Type: "file"},
		{Root: workspace, Path: "not-a-file", FileName: "not-a-file", Type: "file"},
		{Root: workspace, Path: "regular", FileName: "regular", Type: "file"},
	}
	options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, rows), workspace)
	if err != nil || len(options) != 1 || options[0].ID != "file-1" || options[0].Text != "regular" {
		t.Fatalf("filesystem metadata check did not skip linked and nonregular paths: %+v, %v", options, err)
	}
}

func TestWorkspaceFileSearchRejectsMalformedAndUnscopedPaths(t *testing.T) {
	workspace := t.TempDir()
	rejected := []struct {
		relativePath string
		fileName     string
	}{
		{relativePath: "/absolute", fileName: "absolute"},
		{relativePath: "C:/drive", fileName: "drive"},
		{relativePath: "C:drive", fileName: "C:drive"},
		{relativePath: `C:\drive`, fileName: `C:\drive`},
		{relativePath: `\server\share`, fileName: `\server\share`},
		{relativePath: `folder\..\outside`, fileName: `folder\..\outside`},
		{relativePath: "folder/../outside:note", fileName: "outside:note"},
		{relativePath: "../outside", fileName: "outside"},
		{relativePath: "folder/../traversal", fileName: "traversal"},
		{relativePath: "bin/.dockpipe/../../outside", fileName: "outside"},
		{relativePath: "folder/./alias", fileName: "alias"},
		{relativePath: "folder//empty", fileName: "empty"},
		{relativePath: "folder/", fileName: "folder"},
		{relativePath: ".", fileName: "."},
		{relativePath: "", fileName: ""},
		{relativePath: "folder/real", fileName: "claim"},
		{relativePath: "folder/bad:label", fileName: "claim"},
		{relativePath: "folder/nul\x00", fileName: "nul\x00"},
	}
	for _, test := range rejected {
		row := workspaceFileFixture{
			Root: workspace, Path: test.relativePath, FileName: test.fileName, Type: "file",
		}
		if options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, []workspaceFileFixture{row}), workspace); err == nil || options != nil {
			t.Fatalf("unsafe file match was accepted: %q", test.relativePath)
		}
	}

	tests := []string{
		`{"files":null}`,
		`{"Files":[]}`,
		`{"files":[],"Files":[]}`,
		`{"files":[null]}`,
		`{"files":[{}]}`,
		fmt.Sprintf(`{"files":[{"root":%q,"path":"name","Path":"alias","file_name":"name","match_type":"file","score":20}]}`, workspace),
		fmt.Sprintf(`{"files":[{"root":%q,"path":"name","file_name":"name","match_type":"other","score":20}]}`, workspace),
		fmt.Sprintf(`{"files":[{"root":%q,"path":"name","file_name":"name","match_type":"file"}]}`, workspace),
	}
	for _, raw := range tests {
		if options, err := projectWorkspaceFiles(context.Background(), json.RawMessage(raw), workspace); err == nil || options != nil {
			t.Fatalf("malformed search reply was accepted: %s", raw)
		}
	}
}

func TestWorkspaceFileSearchSkipsUnsupportedLocalNamesAndKeepsSiblings(t *testing.T) {
	workspace := t.TempDir()
	names := []string{"first.md", "line\u2028break.md", "direction\u202efile.md"}
	if runtime.GOOS != "windows" {
		names = append(names, "draft:note.md", "literal\\separator.md", "control\x01.md", "line\nbreak.md", "tab\t.md", " ")
	}
	names = append(names, "last.md")
	rows := make([]workspaceFileFixture, 0, len(names)+1)
	for _, name := range names {
		if err := os.WriteFile(filepath.Join(workspace, name), nil, 0o600); err != nil {
			t.Fatal(err)
		}
		rows = append(rows, workspaceFileFixture{Root: workspace, Path: name, FileName: name, Type: "file"})
	}
	rows = append(rows, workspaceFileFixture{
		Root: workspace, Path: strings.Repeat("folder/", 600) + "large.md", FileName: "large.md", Type: "file",
	})
	options, err := projectWorkspaceFiles(context.Background(), encodeWorkspaceFileFixture(t, rows), workspace)
	if err != nil || len(options) != 2 || options[0].ID != "file-1" || options[0].Text != "first.md" ||
		options[1].ID != "file-2" || options[1].Text != "last.md" {
		t.Fatalf("unsupported local names affected valid siblings: %+v, %v", options, err)
	}
}

func TestWorkspaceFileSearchBoundsRequestAndResponse(t *testing.T) {
	request := InspectionRequest{Section: InspectWorkspaceFiles, Search: strings.Repeat("é", 128)}
	if err := request.Validate(); err != nil || request.Section.supportsPages() {
		t.Fatalf("valid workspace file request failed or advertised pagination: %v", err)
	}
	for _, query := range []string{"", "  ", "line\nline", "direction\u200e", strings.Repeat("é", 129)} {
		request.Search = query
		if err := request.Validate(); err == nil {
			t.Fatalf("workspace file search accepted invalid query %q", query)
		}
	}
	request.Search = "file"
	request.Thread = "native-thread"
	if err := request.Validate(); err == nil {
		t.Fatal("workspace file search accepted a thread filter")
	}

	workspace := t.TempDir()
	largeReply := json.RawMessage(strings.Repeat(" ", maxFrameBytes) + `{"files":[]}`)
	if options, err := projectWorkspaceFiles(context.Background(), largeReply, workspace); err == nil || options != nil {
		t.Fatal("workspace file search accepted an oversized response")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	raw := encodeWorkspaceFileFixture(t, []workspaceFileFixture{
		{Root: workspace, Path: "file", FileName: "file", Type: "file"},
	})
	if options, err := projectWorkspaceFiles(ctx, raw, workspace); !errors.Is(err, context.Canceled) || options != nil {
		t.Fatalf("workspace file search ignored cancellation: %v", err)
	}
}

func encodeWorkspaceFileFixture(t *testing.T, rows []workspaceFileFixture) json.RawMessage {
	t.Helper()
	data, err := json.Marshal(map[string][]workspaceFileFixture{"files": rows})
	if err != nil {
		t.Fatal(err)
	}
	return data
}
