package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"path/filepath"
	"sort"
	"strings"
	"unicode/utf8"
)

func projectInspectionModels(raw json.RawMessage) ([]InspectionOption, error) {
	var response modelCatalogResponse
	if !uniqueJSONObjectKeys(raw) || json.Unmarshal(raw, &response) != nil || response.Data == nil ||
		len(response.Data) > maxInspectionRows || catalogHasNextPage(response.NextCursor) {
		return nil, errInspectionResponse
	}
	options := make([]InspectionOption, 0, len(response.Data))
	seen := make(map[string]bool, len(response.Data))
	for _, item := range response.Data {
		var model modelCatalogEntry
		if !uniqueJSONObjectKeys(item) || json.Unmarshal(item, &model) != nil || !validID(model.ID) ||
			seen[model.ID] || len(model.SupportedReasoningEfforts) > maxInspectionEfforts {
			return nil, errInspectionResponse
		}
		seen[model.ID] = true
		option := InspectionOption{ID: model.ID, Text: model.ID}
		efforts := make(map[string]bool, len(model.SupportedReasoningEfforts))
		for _, item := range model.SupportedReasoningEfforts {
			var effort modelCatalogEffort
			if !uniqueJSONObjectKeys(item) || json.Unmarshal(item, &effort) != nil || !validID(effort.ReasoningEffort) || efforts[effort.ReasoningEffort] {
				return nil, errInspectionResponse
			}
			efforts[effort.ReasoningEffort] = true
			option.Efforts = append(option.Efforts, effort.ReasoningEffort)
		}
		options = append(options, option)
	}
	return options, nil
}

type inspectionAccount struct {
	Type     string `json:"type"`
	PlanType string `json:"planType"`
}

func (s *Supervisor) inspectAccount(ctx context.Context, client *protocolClient) (inspectionAccount, error) {
	raw, err := s.lifecycleRequest(ctx, client, "account/read", map[string]any{"refreshToken": false})
	if err != nil {
		return inspectionAccount{}, err
	}
	var response struct {
		Account json.RawMessage `json:"account"`
	}
	if !uniqueJSONObjectKeys(raw) || json.Unmarshal(raw, &response) != nil || len(response.Account) == 0 {
		return inspectionAccount{}, errInspectionResponse
	}
	if string(response.Account) == "null" {
		return inspectionAccount{}, nil
	}
	var account inspectionAccount
	if !uniqueJSONObjectKeys(response.Account) || json.Unmarshal(response.Account, &account) != nil {
		return inspectionAccount{}, errInspectionResponse
	}
	switch account.Type {
	case "chatgpt", "apiKey", "amazonBedrock":
		return account, nil
	default:
		return inspectionAccount{}, errInspectionResponse
	}
}

func (a inspectionAccount) description() string {
	switch a.Type {
	case "chatgpt":
		plan := inspectionPlanName(a.PlanType)
		if plan != "" {
			return "Signed in to ChatGPT (" + plan + ")"
		}
		return "Signed in to ChatGPT"
	case "apiKey":
		return "Using an API key"
	case "amazonBedrock":
		return "Using Amazon Bedrock"
	default:
		return "Signed out"
	}
}

func inspectionPlanName(plan string) string {
	switch plan {
	case "free":
		return "Free"
	case "go":
		return "Go"
	case "plus":
		return "Plus"
	case "pro":
		return "Pro"
	case "prolite":
		return "Pro Lite"
	case "team":
		return "Team"
	case "business", "self_serve_business_usage_based":
		return "Business"
	case "enterprise", "enterprise_cbp_usage_based":
		return "Enterprise"
	case "edu":
		return "Edu"
	default:
		return ""
	}
}

type inspectionUsageWindow struct {
	UsedPercent       *int `json:"usedPercent"`
	WindowDurationMin *int `json:"windowDurationMins"`
}

func projectInspectionUsage(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		RateLimits *struct {
			Primary   *inspectionUsageWindow `json:"primary"`
			Secondary *inspectionUsageWindow `json:"secondary"`
		} `json:"rateLimits"`
	}
	if !uniqueJSONObjectKeys(raw) || json.Unmarshal(raw, &response) != nil || response.RateLimits == nil {
		return nil, errInspectionResponse
	}
	windows := []struct {
		id     string
		name   string
		window *inspectionUsageWindow
	}{
		{id: "primary", name: "Primary window", window: response.RateLimits.Primary},
		{id: "secondary", name: "Secondary window", window: response.RateLimits.Secondary},
	}
	options := make([]InspectionOption, 0, len(windows))
	for _, entry := range windows {
		if entry.window == nil {
			continue
		}
		window := entry.window
		if window.UsedPercent == nil || *window.UsedPercent < 0 || *window.UsedPercent > 100 {
			return nil, errInspectionResponse
		}
		label := entry.name
		if window.WindowDurationMin != nil {
			if *window.WindowDurationMin <= 0 || *window.WindowDurationMin > 365*24*60 {
				return nil, errInspectionResponse
			}
			label = fmt.Sprintf("%s (%d min)", label, *window.WindowDurationMin)
		}
		options = append(options, InspectionOption{ID: entry.id, Text: fmt.Sprintf("%s · %d%% remaining", label, 100-*window.UsedPercent)})
	}
	return options, nil
}

func projectInspectionSkills(raw json.RawMessage, workspace string) ([]InspectionOption, error) {
	var response struct {
		Data []struct {
			Cwd    string            `json:"cwd"`
			Skills []inspectionSkill `json:"skills"`
		} `json:"data"`
	}
	if !uniqueJSONObjectKeys(raw) || json.Unmarshal(raw, &response) != nil || len(response.Data) != 1 {
		return nil, errInspectionResponse
	}
	entry := response.Data[0]
	if !filepath.IsAbs(entry.Cwd) || filepath.Clean(entry.Cwd) != workspace || len(entry.Skills) > maxInspectionRows {
		return nil, errInspectionResponse
	}
	options := make([]InspectionOption, 0, len(entry.Skills))
	positions := make(map[string]int, len(entry.Skills))
	for _, skill := range entry.Skills {
		if !validSkillDisplayName(skill.Name) || skill.Enabled == nil {
			return nil, errInspectionResponse
		}
		position, exists := positions[skill.Name]
		if exists {
			if *skill.Enabled {
				options[position].Text = statusLabel(skill.Name, true)
			}
			continue
		}
		positions[skill.Name] = len(options)
		digest := sha256.Sum256([]byte(skill.Name))
		options = append(options, InspectionOption{ID: "skill-" + hex.EncodeToString(digest[:]), Text: statusLabel(skill.Name, *skill.Enabled)})
	}
	return options, nil
}

func validSkillDisplayName(name string) bool {
	const maxSkillNameCharacters = 128
	return name != "" && strings.TrimSpace(name) == name && !strings.ContainsAny(name, "\r\n\t") &&
		validToolText(name, maxSkillNameCharacters*utf8.UTFMax) && utf8.RuneCountInString(name) <= maxSkillNameCharacters
}

type inspectionSkill struct {
	Name    string `json:"name"`
	Enabled *bool  `json:"enabled"`
}

func projectInspectionConfig(raw json.RawMessage, section InspectionSection) ([]InspectionOption, error) {
	var response struct {
		Config *struct {
			MCP     map[string]json.RawMessage `json:"mcp_servers"`
			Plugins map[string]json.RawMessage `json:"plugins"`
		} `json:"config"`
	}
	if !uniqueJSONObjectKeys(raw) || json.Unmarshal(raw, &response) != nil || response.Config == nil {
		return nil, errInspectionResponse
	}
	entries := response.Config.MCP
	if section == InspectPlugins {
		entries = response.Config.Plugins
	}
	if len(entries) > maxInspectionRows {
		return nil, errInspectionResponse
	}
	names := make([]string, 0, len(entries))
	for name := range entries {
		names = append(names, name)
	}
	sort.Strings(names)

	options := make([]InspectionOption, 0, len(entries))
	for _, key := range names {
		id, name := key, key
		if section == InspectPlugins {
			var source string
			var found bool
			name, source, found = strings.Cut(key, "@")
			if found && !validConfigName(source) {
				return nil, errInspectionResponse
			}
			digest := sha256.Sum256([]byte(key))
			id = "plugin-" + hex.EncodeToString(digest[:])
		}
		var entry struct {
			Enabled *bool `json:"enabled"`
		}
		if !validConfigName(name) || !uniqueJSONObjectKeys(entries[key]) || json.Unmarshal(entries[key], &entry) != nil {
			return nil, errInspectionResponse
		}
		enabled := entry.Enabled == nil || *entry.Enabled
		options = append(options, InspectionOption{ID: id, Text: statusLabel(name, enabled)})
	}
	return options, nil
}

// Native MCP names and each segment of a plugin key use the same ASCII set.
func validConfigName(name string) bool {
	if len(name) == 0 || len(name) > 128 {
		return false
	}
	for _, character := range name {
		if (character < 'a' || character > 'z') && (character < 'A' || character > 'Z') &&
			(character < '0' || character > '9') && character != '_' && character != '-' {
			return false
		}
	}
	return true
}

func statusLabel(name string, enabled bool) string {
	if enabled {
		return name + " · Enabled"
	}
	return name + " · Disabled"
}
