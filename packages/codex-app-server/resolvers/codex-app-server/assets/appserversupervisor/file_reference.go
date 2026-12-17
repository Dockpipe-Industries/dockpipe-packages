package appserversupervisor

import (
	"context"
	"errors"
	"strings"
)

// ErrFileReferenceUnavailable means the reviewed text or workspace path
// could not be verified before writing the turn.
var ErrFileReferenceUnavailable = errors.New("the selected file reference is unavailable")

type nativeTextRange struct {
	Start int `json:"start"`
	End   int `json:"end"`
}

type nativeFileSpan struct {
	ByteRange   nativeTextRange `json:"byteRange"`
	Placeholder string          `json:"placeholder"`
}

type nativeFileText struct {
	Type     string           `json:"type"`
	Text     string           `json:"text"`
	Elements []nativeFileSpan `json:"text_elements"`
}

// StartFileReferenceTurnWithClaim annotates an already visible relative path.
// A text element has no file contents and grants no filesystem permissions.
func (s *Supervisor) StartFileReferenceTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt string,
	path string,
	beforeWrite func() error,
) (LifecycleReference, error) {
	return s.StartFileReferencesTurnWithClaim(ctx, reference, policy, prompt, []string{path}, beforeWrite)
}

// ValidFileReferences checks the visible suffix before a provider session starts.
func ValidFileReferences(prompt string, paths []string) bool {
	if len(paths) < 1 || len(paths) > 4 || !validTransientPrompt(prompt) {
		return false
	}
	seen := make(map[string]bool)
	for _, path := range paths {
		if seen[path] || !validToolText(path, maxInspectionFilePathBytes) || !validWorkspaceSearchPath(path) ||
			strings.TrimSpace(path) != path || strings.ContainsAny(path, "\\:\r\n\t\u2028\u2029") {
			return false
		}
		seen[path] = true
	}
	body, matches := strings.CutSuffix(prompt, "\n\n@"+strings.Join(paths, "\n@"))
	return matches && strings.TrimSpace(body) != ""
}

// StartFileReferencesTurnWithClaim annotates only the reviewed final paragraph.
func (s *Supervisor) StartFileReferencesTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt string,
	paths []string,
	beforeWrite func() error,
) (LifecycleReference, error) {
	if !s.initialization.StableWire || !ValidFileReferences(prompt, paths) {
		return LifecycleReference{}, ErrFileReferenceUnavailable
	}
	// Codex uses UTF-8 byte offsets. Work backwards so earlier mentions in
	// the body cannot be mistaken for the reviewed suffix.
	spans := make([]nativeFileSpan, len(paths))
	end := len(prompt)
	for i := len(paths) - 1; i >= 0; i-- {
		marker := "@" + paths[i]
		start := end - len(marker)
		spans[i] = nativeFileSpan{
			ByteRange:   nativeTextRange{Start: start, End: end},
			Placeholder: marker,
		}
		end = start - 1
	}
	text := nativeFileText{Type: "text", Text: prompt, Elements: spans}
	input := turnStartInput{items: []any{text}, fileReferences: paths}
	return s.startTurn(ctx, reference, policy, input, beforeWrite)
}
