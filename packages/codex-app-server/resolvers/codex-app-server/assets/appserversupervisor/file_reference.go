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
	marker := "@" + path
	body, matches := strings.CutSuffix(prompt, "\n\n"+marker)
	if !s.initialization.StableWire || !validTransientPrompt(prompt) || !matches || strings.TrimSpace(body) == "" ||
		!validToolText(path, maxInspectionFilePathBytes) || !validWorkspaceSearchPath(path) ||
		strings.TrimSpace(path) != path || strings.ContainsAny(path, "\\:\r\n\t\u2028\u2029") {
		return LifecycleReference{}, ErrFileReferenceUnavailable
	}
	// Codex uses UTF-8 byte offsets, including for non-ASCII prompts and names.
	span := nativeFileSpan{
		ByteRange:   nativeTextRange{Start: len(prompt) - len(marker), End: len(prompt)},
		Placeholder: marker,
	}
	text := nativeFileText{Type: "text", Text: prompt, Elements: []nativeFileSpan{span}}
	input := turnStartInput{items: []any{text}, fileReference: path}
	return s.startTurn(ctx, reference, policy, input, beforeWrite)
}
