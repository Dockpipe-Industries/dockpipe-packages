package appserversupervisor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"unicode/utf8"
)

const maxInspectionFilePathBytes = 4096

type workspaceFileSearchMatch struct {
	Root     string  `json:"root"`
	Path     string  `json:"path"`
	FileName string  `json:"file_name"`
	Type     string  `json:"match_type"`
	Score    *uint32 `json:"score"`
}

func (s *Supervisor) inspectWorkspaceFiles(ctx context.Context, client *protocolClient, workspace, query string) ([]InspectionOption, error) {
	result, err := s.lifecycleRequest(ctx, client, "fuzzyFileSearch", map[string]any{
		"query": query, "roots": []string{workspace},
	})
	if err != nil {
		return nil, err
	}
	return projectWorkspaceFiles(ctx, result, workspace)
}

func projectWorkspaceFiles(ctx context.Context, raw json.RawMessage, workspace string) ([]InspectionOption, error) {
	var response struct {
		Files json.RawMessage `json:"files"`
	}
	if len(raw) > maxFrameBytes || !utf8.Valid(raw) ||
		!uniqueJSONObjectKeys(raw, "files") || json.Unmarshal(raw, &response) != nil {
		return nil, errInspectionResponse
	}
	rows := json.NewDecoder(bytes.NewReader(response.Files))
	if token, err := rows.Token(); err != nil || token != json.Delim('[') {
		return nil, errInspectionResponse
	}

	options := make([]InspectionOption, 0, maxInspectionRows)
	seen := make(map[string]bool)
	for rows.More() {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		var rawMatch json.RawMessage
		if err := rows.Decode(&rawMatch); err != nil {
			return nil, errInspectionResponse
		}
		relativePath, isFile, err := projectWorkspaceFileMatch(rawMatch, workspace)
		if err != nil {
			return nil, err
		}
		// Validate the entire response while avoiding filesystem work once
		// the first 64 distinct, present file matches have been selected.
		if !isFile || len(options) >= maxInspectionRows || seen[relativePath] {
			continue
		}
		seen[relativePath] = true
		regular, err := workspaceRegularFile(ctx, workspace, relativePath)
		if err != nil {
			return nil, err
		}
		if regular {
			options = append(options, InspectionOption{ID: "file-" + strconv.Itoa(len(options)+1), Text: relativePath})
		}
	}
	if token, err := rows.Token(); err != nil || token != json.Delim(']') {
		return nil, errInspectionResponse
	}
	return options, nil
}

func projectWorkspaceFileMatch(raw json.RawMessage, workspace string) (string, bool, error) {
	var match workspaceFileSearchMatch
	if !uniqueJSONObjectKeys(raw, "root", "path", "file_name", "match_type", "score") ||
		json.Unmarshal(raw, &match) != nil || match.Root != workspace || match.Score == nil {
		return "", false, errInspectionResponse
	}
	relativePath := filepath.ToSlash(match.Path)
	if !validWorkspaceSearchPath(relativePath) || path.Base(relativePath) != match.FileName {
		return "", false, errInspectionResponse
	}
	if match.Type != "file" && match.Type != "directory" {
		return "", false, errInspectionResponse
	}
	// The runtime materializes packages, logs and other sessions under this
	// workspace-relative directory. Check scope first, then skip these rows
	// before filesystem inspection or assigning a visible result number.
	if strings.HasPrefix(relativePath, "bin/.dockpipe/") {
		return "", false, nil
	}
	if match.Type == "directory" || strings.TrimSpace(relativePath) == "" ||
		!validToolText(relativePath, maxInspectionFilePathBytes) ||
		strings.ContainsAny(relativePath, "\\:\r\n\t\u2028\u2029") {
		// A scoped native name may be unsuitable for display as a portable
		// path. Keep processing the ranked page without exposing that name.
		return "", false, nil
	}
	return relativePath, true, nil
}

func validWorkspaceSearchPath(relativePath string) bool {
	// Check both separator conventions for ambiguous traversal and roots.
	// Unix backslashes remain literal in the basename check and projection.
	portable := strings.ReplaceAll(relativePath, "\\", "/")
	if portable == "." || !fs.ValidPath(portable) || strings.ContainsRune(relativePath, '\x00') ||
		!filepath.IsLocal(relativePath) {
		return false
	}
	if len(portable) >= 2 && portable[1] == ':' {
		first := portable[0]
		if first >= 'A' && first <= 'Z' || first >= 'a' && first <= 'z' {
			return false
		}
	}
	if runtime.GOOS == "windows" {
		for _, part := range strings.Split(relativePath, "/") {
			if strings.TrimRight(part, " .") != part {
				return false
			}
		}
	}
	return true
}

// Check filesystem metadata with Lstat one component at a time and skip
// links. The caller must revalidate if the user later chooses to open a file.
func workspaceRegularFile(ctx context.Context, workspace, relativePath string) (bool, error) {
	parts := strings.Split(relativePath, "/")
	current := workspace
	for index, part := range parts {
		if err := ctx.Err(); err != nil {
			return false, err
		}
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if errors.Is(err, fs.ErrNotExist) {
			return false, nil
		}
		if err != nil {
			return false, errInspectionResponse
		}
		if index == len(parts)-1 {
			return info.Mode().IsRegular(), nil
		}
		if !info.IsDir() {
			return false, nil
		}
	}
	return false, nil
}
