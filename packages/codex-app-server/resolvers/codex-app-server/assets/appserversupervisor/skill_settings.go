package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
)

var (
	ErrSkillSettingStale       = errors.New("the selected skill setting is unavailable or changed")
	ErrSkillSettingUnconfirmed = errors.New("the skill setting may have changed; refresh before another action")
	ErrSkillSettingConfirmed   = errors.New("the skill setting was confirmed before shutdown failed")
)

// SkillSettingRequest binds an explicit profile change to a reviewed settings row.
// The caller cannot supply a native path or a name-based rule.
type SkillSettingRequest struct {
	Expected InspectionOption
	Enable   bool
}

type skillSetting struct {
	metadata nativeSkillMetadata
	identity [sha256.Size]byte
	enabled  bool
}

func (setting skillSetting) option() InspectionOption {
	state := "Disabled"
	if setting.enabled {
		state = "Enabled"
	}
	return InspectionOption{
		ID:   "setting-" + hex.EncodeToString(setting.identity[:]),
		Text: setting.metadata.Name + " · " + setting.metadata.Scope + " · " + state,
	}
}

func (s *Supervisor) currentSkillSettings(ctx context.Context, client *protocolClient, workspace string) ([]skillSetting, error) {
	raw, err := s.lifecycleRequest(ctx, client, "skills/list", map[string]any{
		"cwds": []string{workspace}, "forceReload": true,
	})
	if err != nil {
		return nil, err
	}
	return projectSkillSettings(raw, workspace, client.profileDigest)
}

func projectSkillSettings(raw json.RawMessage, workspace string, profile [sha256.Size]byte) ([]skillSetting, error) {
	if profile == [sha256.Size]byte{} {
		return nil, errInspectionResponse
	}
	rows, err := skillCatalogRows(raw, workspace)
	if err != nil {
		return nil, err
	}
	var settings []skillSetting
	var names, paths []string
	for _, row := range rows {
		fields, valid := objectFields(row, "name", "description", "path", "scope", "enabled",
			"dependencies", "interface", "shortDescription", "pluginId")
		var skill nativeSkillMetadata
		var enabled *bool
		if !valid || json.Unmarshal(row, &skill) != nil || skill.Name == "" || skill.Path == "" ||
			json.Unmarshal(fields["enabled"], &enabled) != nil || enabled == nil {
			return nil, errInspectionResponse
		}
		// Include disabled and managed rows when checking for collisions.
		names = append(names, skill.Name)
		paths = append(paths, skill.Path)
		if skill.PluginID != nil || (skill.Scope != "user" && skill.Scope != "repo") || !validSelectableSkill(skill) {
			continue
		}
		key := strings.Join([]string{"dockpipe-skill-setting-v1", hex.EncodeToString(profile[:]),
			workspace, skill.Name, skill.Path, skill.Scope, *skill.Description}, "\x00")
		settings = append(settings, skillSetting{
			metadata: skill,
			identity: sha256.Sum256([]byte(key)),
			enabled:  *enabled,
		})
	}

	unique := make([]skillSetting, 0, len(settings))
	for _, setting := range settings {
		if ambiguousSkillName(setting.metadata.Name, names) || ambiguousSkillName(setting.metadata.Path, paths) {
			continue
		}
		unique = append(unique, setting)
		if len(unique) == maxInspectionRows {
			break
		}
	}
	return unique, nil
}

// ApplySkillSetting rechecks a reviewed selection, writes exactly one path rule,
// and verifies the effective status with a fresh list. Codex offers no atomic
// compare-and-write for skills. Never retry a dispatched write automatically.
func ApplySkillSetting(parent context.Context, executable, workspace string, request SkillSettingRequest) error {
	clean, valid := boundedLocalPath(workspace)
	id, prefixed := strings.CutPrefix(request.Expected.ID, "setting-")
	if !valid || !prefixed || !validSkillDigest(id) || request.Expected.Text == "" ||
		len(request.Expected.Efforts) != 0 {
		return ErrSkillSettingStale
	}
	ctx, cancel := context.WithTimeout(parent, inspectionDeadline)
	defer cancel()
	supervisor, err := newInspectionSupervisor(inspectionLauncher(executable), nil)
	if err != nil {
		return err
	}
	err = supervisor.Start(ctx)
	if err == nil {
		err = supervisor.applySkillSetting(ctx, clean, request)
	}
	shutdownErr := supervisor.shutdownInspection()
	if err == nil && shutdownErr != nil {
		return errors.Join(ErrSkillSettingConfirmed, shutdownErr)
	}
	return errors.Join(err, shutdownErr)
}

func (s *Supervisor) applySkillSetting(ctx context.Context, workspace string, request SkillSettingRequest) error {
	client, ready := s.lifecycleReady()
	if !ready {
		return ErrLifecycleUnavailable
	}
	settings, err := s.currentSkillSettings(ctx, client, workspace)
	if err != nil {
		return err
	}
	for _, setting := range settings {
		option := setting.option()
		if option.ID != request.Expected.ID || option.Text != request.Expected.Text || setting.enabled == request.Enable {
			continue
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		reply, err := s.lifecycleRequest(ctx, client, "skills/config/write", map[string]any{
			"path": setting.metadata.Path, "enabled": request.Enable,
		})
		if err != nil {
			return errors.Join(ErrSkillSettingUnconfirmed, err)
		}
		fields, valid := objectFields(reply, "effectiveEnabled")
		var effective *bool
		if !valid || json.Unmarshal(fields["effectiveEnabled"], &effective) != nil ||
			effective == nil || *effective != request.Enable {
			return ErrSkillSettingUnconfirmed
		}
		refreshed, err := s.currentSkillSettings(ctx, client, workspace)
		if err != nil {
			return errors.Join(ErrSkillSettingUnconfirmed, err)
		}
		for _, current := range refreshed {
			if setting.identity == current.identity && current.enabled == request.Enable {
				return nil
			}
		}
		return ErrSkillSettingUnconfirmed
	}
	return ErrSkillSettingStale
}
