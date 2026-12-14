package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"path/filepath"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	skillIDPrefix            = "skill-"
	maxSkillCatalogRows      = 256
	maxSkillDescriptionBytes = 16 * 1024
	maxSkillPluginIDBytes    = 1024
)

// ErrSkillUnavailable means the selected skill cannot be resolved in the
// current workspace. No prompt or claim is dispatched in this case.
var ErrSkillUnavailable = errors.New("the selected Codex skill is unavailable")

type nativeSkillMetadata struct {
	Name        string  `json:"name"`
	Description *string `json:"description"`
	Path        string  `json:"path"`
	Scope       string  `json:"scope"`
	PluginID    *string `json:"pluginId"`
}

type nativeSkillInput struct {
	Type string `json:"type"`
	Name string `json:"name"`
	Path string `json:"path"`
}

type selectableSkill struct {
	id    string
	input nativeSkillInput
}

// StartSkillTurnWithClaim sends unchanged text and one freshly resolved
// native skill. A missing, stale, or ambiguous selection fails before the
// turn request and its write claim. The selected path stays in the provider
// transport and is never written to supervisor stores.
func (s *Supervisor) StartSkillTurnWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	text string,
	skillID string,
	beforeWrite func() error,
) (LifecycleReference, error) {
	if !s.initialization.StableWire || !validSkillID(skillID) {
		return LifecycleReference{}, ErrSkillUnavailable
	}
	if !validTransientPrompt(text) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}
	input := turnStartInput{items: []any{nativePromptInputItem{Type: "text", Text: text}}, skillID: skillID}
	return s.startTurn(ctx, reference, policy, input, beforeWrite)
}

func validSkillID(id string) bool {
	digest, ok := strings.CutPrefix(id, skillIDPrefix)
	return ok && validSkillDigest(digest)
}

func validSkillDigest(digest string) bool {
	if len(digest) != 2*sha256.Size {
		return false
	}
	for _, value := range digest {
		if !('0' <= value && value <= '9') && !('a' <= value && value <= 'f') {
			return false
		}
	}
	return true
}

func (s *Supervisor) currentSkillChoices(ctx context.Context, client *protocolClient, workspace string) ([]selectableSkill, error) {
	result, err := s.lifecycleRequest(ctx, client, "skills/list", map[string]any{
		"cwds": []string{workspace}, "forceReload": true,
	})
	if err != nil {
		return nil, err
	}
	return projectSkillChoices(result, workspace)
}

func (s *Supervisor) selectCurrentSkill(ctx context.Context, client *protocolClient, workspace, id string) (nativeSkillInput, error) {
	choices, err := s.currentSkillChoices(ctx, client, workspace)
	if err != nil {
		if ctx.Err() != nil {
			return nativeSkillInput{}, ctx.Err()
		}
		return nativeSkillInput{}, ErrSkillUnavailable
	}
	for _, choice := range choices {
		if choice.id == id {
			return choice.input, nil
		}
	}
	return nativeSkillInput{}, ErrSkillUnavailable
}

func skillCatalogRows(raw json.RawMessage, workspace string) ([]json.RawMessage, error) {
	if !utf8.Valid(raw) {
		return nil, errInspectionResponse
	}
	envelope, valid := objectFields(raw, "data")
	var data []json.RawMessage
	if !valid || json.Unmarshal(envelope["data"], &data) != nil || len(data) != 1 {
		return nil, errInspectionResponse
	}
	entry, valid := objectFields(data[0], "cwd", "skills", "errors")
	var cwd string
	var rows []json.RawMessage
	if !valid || json.Unmarshal(entry["cwd"], &cwd) != nil || cwd != workspace ||
		json.Unmarshal(entry["skills"], &rows) != nil || rows == nil || len(rows) > maxSkillCatalogRows {
		return nil, errInspectionResponse
	}
	if reported := entry["errors"]; len(reported) != 0 {
		var skillErrors []json.RawMessage
		if json.Unmarshal(reported, &skillErrors) != nil || skillErrors == nil || len(skillErrors) != 0 {
			return nil, errInspectionResponse
		}
	}

	return rows, nil
}

func projectSkillChoices(raw json.RawMessage, workspace string) ([]selectableSkill, error) {
	rows, err := skillCatalogRows(raw, workspace)
	if err != nil {
		return nil, err
	}
	enabled := make([]nativeSkillMetadata, 0, len(rows))
	names := make([]string, 0, len(rows))
	pathCounts := make(map[string]int, len(rows))
	for _, row := range rows {
		var fields map[string]json.RawMessage
		if json.Unmarshal(row, &fields) != nil || fields == nil {
			continue
		}
		if !uniqueJSONObjectKeys(row) {
			return nil, errInspectionResponse
		}
		var permitted *bool
		if json.Unmarshal(fields["enabled"], &permitted) != nil {
			permitted = nil
		}
		if permitted != nil && !*permitted {
			continue
		}
		// A malformed row may still be enabled. Count its readable name and
		// path before validating the rest of the row so a second possible
		// source cannot appear as a unique choice in the picker.
		var name, path string
		if json.Unmarshal(fields["name"], &name) == nil && name != "" {
			names = append(names, name)
		}
		if json.Unmarshal(fields["path"], &path) == nil && path != "" {
			pathCounts[path]++
		}
		var metadata nativeSkillMetadata
		if permitted != nil && nestedObjectFields(row, "name", "description", "path", "scope", "enabled", "dependencies", "interface", "shortDescription", "pluginId") &&
			json.Unmarshal(row, &metadata) == nil {
			enabled = append(enabled, metadata)
		}
	}

	choices := make([]selectableSkill, 0, min(len(enabled), maxInspectionRows))
	for _, metadata := range enabled {
		if !validSelectableSkill(metadata) || pathCounts[metadata.Path] != 1 || ambiguousSkillName(metadata.Name, names) {
			continue
		}
		identity := []string{"dockpipe-codex-skill-v1", workspace, metadata.Name, metadata.Path, metadata.Scope, *metadata.Description}
		if metadata.PluginID != nil {
			// Older native catalogs omit this field. An omitted or null ID
			// keeps the same selection, while a plugin change invalidates it.
			identity = append(identity, *metadata.PluginID)
		}
		key := strings.Join(identity, "\x00")
		digest := sha256.Sum256([]byte(key))
		choices = append(choices, selectableSkill{
			id:    skillIDPrefix + hex.EncodeToString(digest[:]),
			input: nativeSkillInput{Type: "skill", Name: metadata.Name, Path: metadata.Path},
		})
		if len(choices) == maxInspectionRows {
			break
		}
	}
	return choices, nil
}

func validSelectableSkill(skill nativeSkillMetadata) bool {
	name := skill.Name
	if !validSkillDisplayName(name) || len(name) > 256 || strings.ContainsAny(name, "/\\") ||
		name == "." || name == ".." || strings.IndexFunc(name, nonPrintableSkillText) >= 0 {
		return false
	}
	if _, valid := boundedLocalPath(skill.Path); !valid || filepath.Base(skill.Path) != "SKILL.md" ||
		!utf8.ValidString(skill.Path) || strings.IndexFunc(skill.Path, nonPrintableSkillText) >= 0 {
		return false
	}
	if skill.Description == nil || len(*skill.Description) > maxSkillDescriptionBytes ||
		strings.TrimSpace(*skill.Description) == "" || strings.ContainsRune(*skill.Description, '\x00') {
		return false
	}
	if skill.PluginID != nil && (len(*skill.PluginID) > maxSkillPluginIDBytes ||
		strings.IndexFunc(*skill.PluginID, nonPrintableSkillText) >= 0) {
		return false
	}
	switch skill.Scope {
	case "user", "repo", "system", "admin":
		return true
	default:
		return false
	}
}

func nonPrintableSkillText(value rune) bool {
	return !unicode.IsPrint(value)
}

func ambiguousSkillName(name string, names []string) bool {
	matches := 0
	for _, candidate := range names {
		if strings.EqualFold(name, candidate) {
			matches++
			if matches > 1 {
				return true
			}
		}
	}
	return false
}
