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
	"time"
	"unicode/utf8"
)

func projectInspectionModels(raw json.RawMessage) ([]InspectionOption, error) {
	var response modelCatalogResponse
	if !uniqueJSONObjectKeys(raw, "data", "nextCursor") || json.Unmarshal(raw, &response) != nil || response.Data == nil ||
		len(response.Data) > maxInspectionRows || catalogHasNextPage(response.NextCursor) {
		return nil, errInspectionResponse
	}
	options := make([]InspectionOption, 0, len(response.Data))
	seen := make(map[string]bool, len(response.Data))
	for _, item := range response.Data {
		var model modelCatalogEntry
		if !uniqueJSONObjectKeys(item, "id", "isDefault", "inputModalities", "supportedReasoningEfforts") ||
			json.Unmarshal(item, &model) != nil || !validID(model.ID) ||
			seen[model.ID] || len(model.SupportedReasoningEfforts) > maxInspectionEfforts {
			return nil, errInspectionResponse
		}
		seen[model.ID] = true
		option := InspectionOption{ID: model.ID, Text: inspectionModelDetails(model)}
		efforts := make(map[string]bool, len(model.SupportedReasoningEfforts))
		for _, item := range model.SupportedReasoningEfforts {
			var effort modelCatalogEffort
			if !uniqueJSONObjectKeys(item, "reasoningEffort") || json.Unmarshal(item, &effort) != nil ||
				!validID(effort.ReasoningEffort) || efforts[effort.ReasoningEffort] {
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
	UsedPercent       *int   `json:"usedPercent"`
	WindowDurationMin *int   `json:"windowDurationMins"`
	ResetsAt          *int64 `json:"resetsAt"`
}

func usageLimitNotice(reason string) string {
	switch reason {
	case "rate_limit_reached":
		return "Rate limit reached"
	case "workspace_owner_credits_depleted":
		return "Workspace owner credits depleted"
	case "workspace_member_credits_depleted":
		return "Workspace member credits depleted"
	case "workspace_owner_usage_limit_reached":
		return "Workspace owner usage limit reached"
	case "workspace_member_usage_limit_reached":
		return "Workspace member usage limit reached"
	default:
		return ""
	}
}

func projectInspectionUsage(raw json.RawMessage) ([]InspectionOption, error) {
	var response struct {
		RateLimits json.RawMessage  `json:"rateLimits"`
		Buckets    *json.RawMessage `json:"rateLimitsByLimitId"`
	}
	if !uniqueJSONObjectKeys(raw, "rateLimits", "rateLimitsByLimitId") || json.Unmarshal(raw, &response) != nil {
		return nil, errInspectionResponse
	}
	var primary struct {
		ID string `json:"limitId"`
	}
	if json.Unmarshal(response.RateLimits, &primary) != nil {
		return nil, errInspectionResponse
	}
	options, err := projectQuotaWindows(response.RateLimits)
	if err != nil || response.Buckets == nil {
		return options, err
	}

	// App Server keys snapshots without an explicit limit ID as "codex".
	if primary.ID == "" {
		primary.ID = "codex"
	}
	var buckets map[string]json.RawMessage
	if !uniqueJSONObjectKeys(*response.Buckets) || json.Unmarshal(*response.Buckets, &buckets) != nil || len(buckets) > maxInspectionRows {
		return nil, errInspectionResponse
	}
	keys := make([]string, 0, len(buckets))
	for key := range buckets {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	defaultRows := options
	number := 0
	for _, key := range keys {
		var bucket struct {
			ID *string `json:"limitId"`
		}
		if strings.TrimSpace(key) == "" || json.Unmarshal(buckets[key], &bucket) != nil || (bucket.ID != nil && *bucket.ID != key) {
			return nil, errInspectionResponse
		}
		rows, err := projectQuotaWindows(buckets[key])
		if err != nil {
			return nil, err
		}
		if key == primary.ID {
			if !sameQuotaWindows(defaultRows, rows) {
				return nil, errInspectionResponse
			}
			continue
		}
		if len(options)+len(rows) > maxInspectionRows {
			return nil, errInspectionResponse
		}
		if len(rows) == 0 {
			continue
		}

		// Neither provider-controlled names nor account-specific keys are display text.
		number++
		for _, row := range rows {
			row.ID = fmt.Sprintf("quota-%d-%s", number, row.ID)
			row.Text = fmt.Sprintf("Additional quota %d · %s", number, row.Text)
			options = append(options, row)
		}
	}
	return options, nil
}

func sameQuotaWindows(left, right []InspectionOption) bool {
	if len(left) != len(right) {
		return false
	}
	for index, row := range left {
		if row.ID != right[index].ID || row.Text != right[index].Text {
			return false
		}
	}
	return true
}

func projectQuotaWindows(raw json.RawMessage) ([]InspectionOption, error) {
	var limits struct {
		ReachedType string           `json:"rateLimitReachedType"`
		Primary     *json.RawMessage `json:"primary"`
		Secondary   *json.RawMessage `json:"secondary"`
		Individual  *json.RawMessage `json:"individualLimit"`
	}
	if !uniqueJSONObjectKeys(raw, "limitId", "rateLimitReachedType", "primary", "secondary", "individualLimit") ||
		json.Unmarshal(raw, &limits) != nil {
		return nil, errInspectionResponse
	}
	windows := []struct {
		id     string
		name   string
		window *json.RawMessage
	}{
		{id: "primary", name: "Primary window", window: limits.Primary},
		{id: "secondary", name: "Secondary window", window: limits.Secondary},
	}
	options := make([]InspectionOption, 0, len(windows)+2)
	if notice := usageLimitNotice(limits.ReachedType); notice != "" {
		options = append(options, InspectionOption{ID: "limit", Text: notice})
	}
	for _, entry := range windows {
		if entry.window == nil {
			continue
		}
		var window inspectionUsageWindow
		if !uniqueJSONObjectKeys(*entry.window, "usedPercent", "windowDurationMins", "resetsAt") ||
			json.Unmarshal(*entry.window, &window) != nil {
			return nil, errInspectionResponse
		}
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
		row, err := quotaOption(entry.id, label, 100-*window.UsedPercent, window.ResetsAt)
		if err != nil {
			return nil, err
		}
		options = append(options, row)
	}
	if limits.Individual != nil {
		row, err := projectIndividualLimit(*limits.Individual)
		if err != nil {
			return nil, err
		}
		options = append(options, row)
	}
	return options, nil
}

func projectIndividualLimit(raw json.RawMessage) (InspectionOption, error) {
	var limit struct {
		Limit            *string `json:"limit"`
		Used             *string `json:"used"`
		RemainingPercent *int    `json:"remainingPercent"`
		ResetsAt         *int64  `json:"resetsAt"`
	}
	if !uniqueJSONObjectKeys(raw, "limit", "used", "remainingPercent", "resetsAt") ||
		json.Unmarshal(raw, &limit) != nil || limit.Limit == nil || limit.Used == nil ||
		limit.RemainingPercent == nil || limit.ResetsAt == nil {
		return InspectionOption{}, errInspectionResponse
	}
	// The provider supplies the percentage directly. Never display the amounts.
	return quotaOption("individual", "Individual spending limit", *limit.RemainingPercent, limit.ResetsAt)
}

func quotaOption(id, label string, remaining int, resetsAt *int64) (InspectionOption, error) {
	if remaining < 0 || remaining > 100 {
		return InspectionOption{}, errInspectionResponse
	}
	text := fmt.Sprintf("%s · %d%% remaining", label, remaining)
	if resetsAt != nil {
		const maxUnixSecond = 253402300799
		if *resetsAt < 0 || *resetsAt > maxUnixSecond {
			return InspectionOption{}, errInspectionResponse
		}
		reset := time.Unix(*resetsAt, 0).UTC()
		text += " · Reset " + reset.Format("2006-01-02 15:04:05 UTC")
	}
	return InspectionOption{ID: id, Text: text}, nil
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

	// Number marketplaces by first appearance in this sorted snapshot.
	// Do not expose their configured names or change the opaque option IDs.
	marketplaces := make(map[string]int)
	options := make([]InspectionOption, 0, len(entries))
	for _, key := range names {
		id, name := key, key
		var source string
		if section == InspectPlugins {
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
		label := statusLabel(name, enabled)
		if source != "" {
			if _, exists := marketplaces[source]; !exists {
				marketplaces[source] = len(marketplaces) + 1
			}
			label += fmt.Sprintf(" · Marketplace %d", marketplaces[source])
		}
		options = append(options, InspectionOption{ID: id, Text: label})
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
