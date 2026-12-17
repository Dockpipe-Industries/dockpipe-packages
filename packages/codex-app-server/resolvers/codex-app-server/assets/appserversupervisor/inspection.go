package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	maxInspectionRows    = 64
	maxInspectionEfforts = 16
	maxInspectionNotices = 16
	maxInspectionCursor  = 2048
	inspectionDeadline   = 8 * time.Second
)

// InspectionSection identifies one explicitly requested native metadata read.
type InspectionSection string

const (
	InspectModels                InspectionSection = "models"
	InspectPermissionProfiles    InspectionSection = "permission_profiles"
	InspectWindowsReadiness      InspectionSection = "windows_readiness"
	InspectHooks                 InspectionSection = "hooks"
	InspectFeatureFlags          InspectionSection = "feature_flags"
	InspectConfigRequirements    InspectionSection = "config_requirements"
	InspectModelProvider         InspectionSection = "model_provider_capabilities"
	InspectAccount               InspectionSection = "account"
	InspectUsage                 InspectionSection = "usage"
	InspectAccountTokens         InspectionSection = "account_tokens"
	InspectWorkspaceMessages     InspectionSection = "workspace_messages"
	InspectThreadGoal            InspectionSection = "thread_goal"
	InspectSkills                InspectionSection = "skills"
	InspectSkillChoices          InspectionSection = "skill_choices"
	InspectSkillSettings         InspectionSection = "skill_settings"
	InspectMCP                   InspectionSection = "mcp"
	InspectMCPStatus             InspectionSection = "mcp_status"
	InspectMCPResources          InspectionSection = "mcp_resources"
	InspectPlugins               InspectionSection = "plugins"
	InspectThreads               InspectionSection = "threads"
	InspectArchivedThreads       InspectionSection = "archived_threads"
	InspectForkPoints            InspectionSection = "fork_points"
	InspectThreadMessages        InspectionSection = "thread_messages"
	InspectSearchThreads         InspectionSection = "search_threads"
	InspectSearchArchivedThreads InspectionSection = "search_archived_threads"
	InspectSearchMessages        InspectionSection = "search_messages"
	InspectWorkspaceFiles        InspectionSection = "workspace_files"
)

var (
	errInspectionResponse            = errors.New("codex inspection returned unsupported metadata")
	ErrInspectionCursor              = errors.New("codex inspection cursor is invalid or stale")
	ErrInspectionNeedsAccount        = errors.New("codex inspection needs an existing ChatGPT account")
	ErrInspectionShutdownUnconfirmed = errors.New("codex inspection child termination could not be confirmed")
)

// Supported reports whether a section has a bounded native read projection.
func (s InspectionSection) Supported() bool {
	switch s {
	case InspectModels, InspectModelProvider, InspectConfigRequirements, InspectPermissionProfiles,
		InspectWindowsReadiness, InspectFeatureFlags, InspectHooks,
		InspectAccount, InspectUsage, InspectAccountTokens, InspectWorkspaceMessages, InspectThreadGoal,
		InspectSkills, InspectSkillChoices, InspectSkillSettings, InspectMCP, InspectMCPStatus, InspectMCPResources, InspectPlugins,
		InspectThreads, InspectArchivedThreads, InspectThreadMessages, InspectForkPoints,
		InspectSearchThreads, InspectSearchArchivedThreads, InspectSearchMessages, InspectWorkspaceFiles:
		return true
	default:
		return false
	}
}

func (s InspectionSection) inheritsFeature(feature string) bool {
	return (s == InspectThreadGoal && feature == "goals") ||
		(s == InspectHooks && feature == "hooks")
}

func (s InspectionSection) supportsPages() bool {
	switch s {
	case InspectThreads, InspectArchivedThreads, InspectThreadMessages, InspectForkPoints,
		InspectSearchThreads, InspectSearchArchivedThreads, InspectSearchMessages:
		return true
	default:
		return false
	}
}

// SupportsSearch reports whether a section accepts a text query.
func (s InspectionSection) SupportsSearch() bool {
	switch s {
	case InspectThreads, InspectArchivedThreads, InspectSearchThreads, InspectSearchArchivedThreads,
		InspectSearchMessages, InspectWorkspaceFiles:
		return true
	default:
		return false
	}
}

// InspectionRequest identifies an explicit read and its section-specific filter.
type InspectionRequest struct {
	Section InspectionSection
	Thread  string
	Search  string
}

// Validate validates filters before a native inspection process is started.
func (request InspectionRequest) Validate() error {
	if request.Section.SupportsSearch() &&
		(!validToolText(request.Search, 256) || strings.ContainsAny(request.Search, "\r\n\t\u2028\u2029")) {
		return errInspectionResponse
	}
	switch request.Section {
	case InspectThreads, InspectArchivedThreads:
		if request.Thread != "" {
			return errInspectionResponse
		}
	case InspectSearchThreads, InspectSearchArchivedThreads, InspectWorkspaceFiles:
		if request.Thread != "" || strings.TrimSpace(request.Search) == "" {
			return errInspectionResponse
		}
	case InspectThreadMessages, InspectForkPoints, InspectThreadGoal:
		if !validID(request.Thread) || request.Search != "" {
			return errInspectionResponse
		}
	case InspectSearchMessages:
		if !validID(request.Thread) || strings.TrimSpace(request.Search) == "" {
			return errInspectionResponse
		}
	default:
		if !request.Section.Supported() || request.Thread != "" || request.Search != "" {
			return errInspectionResponse
		}
	}
	return nil
}

// InspectionOption is the complete metadata projection allowed out of the adapter.
type InspectionOption struct {
	ID      string
	Text    string
	Efforts []string
}

// InspectionPage contains projected options and an optional continuation cursor.
type InspectionPage struct {
	Options    []InspectionOption
	NextCursor string
}

// Inspect reads one section from a dedicated App Server child with an in-memory
// audit. The child receives only initialization and allowlisted read requests.
func Inspect(parent context.Context, executable, workspace string, section InspectionSection) ([]InspectionOption, error) {
	return InspectWithRequest(parent, executable, workspace, InspectionRequest{Section: section})
}

// InspectWithRequest performs the section's bounded read with optional filters.
func InspectWithRequest(parent context.Context, executable, workspace string, request InspectionRequest) ([]InspectionOption, error) {
	page, err := InspectPageWithRequest(parent, executable, workspace, request, "")
	return page.Options, err
}

// InspectPageWithRequest reads the first page or a continuation of a browsable
// section. An empty cursor starts from the most recent results.
func InspectPageWithRequest(parent context.Context,
	executable, workspace string,
	request InspectionRequest,
	cursor string,
) (InspectionPage, error) {
	cleanWorkspace, valid := boundedLocalPath(workspace)
	if !valid || request.Validate() != nil {
		return InspectionPage{}, errInspectionResponse
	}
	if cursor != "" && (!request.Section.supportsPages() || !validInspectionCursor(cursor)) {
		return InspectionPage{}, ErrInspectionCursor
	}
	var historyCursor inspectionHistoryCursor
	if request.Section == InspectForkPoints && cursor != "" {
		var err error
		historyCursor, err = decodeInspectionHistoryCursor(cursor, cleanWorkspace, request.Thread, forkPointScope)
		if err != nil {
			return InspectionPage{}, err
		}
	}
	if cursor != "" && (request.Section == InspectThreadMessages || request.Section == InspectSearchMessages) {
		var err error
		historyCursor, err = decodeInspectionHistoryCursor(cursor, cleanWorkspace, request.Thread, request.Search)
		if err != nil {
			return InspectionPage{}, err
		}
	}
	ctx, cancel := context.WithTimeout(parent, inspectionDeadline)
	defer cancel()

	launcher := inspectionLauncher(executable)
	launcher.inspectSection = request.Section
	supervisor, err := newInspectionSupervisor(launcher, nil)
	if err != nil {
		return InspectionPage{}, err
	}
	var page InspectionPage
	err = supervisor.Start(ctx)
	if err == nil {
		page, err = supervisor.inspect(ctx, cleanWorkspace, request, cursor, historyCursor)
	}
	if err == nil {
		err = ctx.Err()
	}
	if err = errors.Join(err, supervisor.shutdownInspection()); err != nil {
		return InspectionPage{}, err
	}
	return page, nil
}

func inspectionLauncher(executable string) HostLauncher {
	return HostLauncher{Executable: executable, Args: []string{"app-server", "--stdio"}, StableWire: true, inspectionOnly: true}
}

type inspectionObserver interface {
	handleNotification(string, json.RawMessage) DisconnectReason
}

func newInspectionSupervisor(launcher Launcher, action inspectionObserver) (*Supervisor, error) {
	deadlines := Deadlines{Startup: 3 * time.Second, Request: 4 * time.Second, Liveness: inspectionDeadline, Shutdown: time.Second, Kill: time.Second}
	initialization := InitializationConfig{
		SchemaVersion: "v2", RequiredCapabilities: []string{"stableV2"}, ClientName: "dockpipe-agents", ClientVersion: "0.1.0",
		Model: PinnedModel, ReasoningEffort: PinnedReasoningEffort, StableWire: true, inspectionOnly: true, threadAction: action,
	}
	return New(providersession.SessionRef{Provider: "codex", SessionID: "inspection"}, launcher, deadlines, initialization)
}

func (s *Supervisor) shutdownInspection() error {
	shutdownCtx, stop := context.WithTimeout(context.Background(), 3*time.Second)
	defer stop()
	err := s.Shutdown(shutdownCtx)
	record := s.ShutdownRecord()
	if !errors.Is(err, ErrNotStarted) && (err != nil || (record.ExitedAt.IsZero() && !record.NoChild)) {
		return errors.Join(err, ErrInspectionShutdownUnconfirmed)
	}
	return err
}

func validInspectionCursor(cursor string) bool {
	if len(cursor) == 0 || len(cursor) > maxInspectionCursor {
		return false
	}
	for index := 0; index < len(cursor); index++ {
		if cursor[index] < 0x21 || cursor[index] > 0x7e {
			return false
		}
	}
	return true
}

// inspectionNotifications consumes a bounded number of passive notices. The
// inspection protocol refuses server requests including authentication callbacks.
func inspectionNotifications() func(string, json.RawMessage) DisconnectReason {
	notices := 0
	return func(method string, raw json.RawMessage) DisconnectReason {
		notices++
		if notices > maxInspectionNotices {
			return DisconnectUnsupportedEvent
		}
		return inspectionPassiveNotice(method, raw)
	}
}

func inspectionPassiveNotice(method string, raw json.RawMessage) DisconnectReason {
	switch method {
	case "configWarning", "deprecationNotice", skillsChangedNotification:
		return validateConfigurationNotice(method, raw)
	case "account/updated", "account/rateLimits/updated":
		if json.Valid(raw) {
			return ""
		}
		return DisconnectMalformedEnvelope
	default:
		return DisconnectUnsupportedEvent
	}
}

func (s *Supervisor) inspect(ctx context.Context,
	workspace string,
	request InspectionRequest,
	cursor string,
	historyCursor inspectionHistoryCursor,
) (InspectionPage, error) {
	client, ready := s.lifecycleReady()
	if !ready {
		return InspectionPage{}, ErrLifecycleUnavailable
	}
	switch request.Section {
	case InspectThreads, InspectArchivedThreads, InspectSearchThreads, InspectSearchArchivedThreads:
		return s.inspectThreadList(ctx, client, workspace, request, cursor)
	case InspectThreadGoal:
		options, err := s.inspectThreadGoal(ctx, client, workspace, request.Thread)
		return InspectionPage{Options: options}, err
	case InspectForkPoints:
		raw, err := s.readInspectionThreadHistory(ctx, client, workspace, request.Thread)
		if err != nil {
			return InspectionPage{}, err
		}
		history, err := inspectForkHistory(raw, workspace, request.Thread)
		if err != nil {
			return InspectionPage{}, err
		}
		return history.page(workspace, request.Thread, historyCursor)
	case InspectThreadMessages, InspectSearchMessages:
		return s.inspectThreadMessages(ctx, client, workspace, request, historyCursor)
	case InspectWorkspaceFiles:
		options, err := s.inspectWorkspaceFiles(ctx, client, workspace, request.Search)
		return InspectionPage{Options: options}, err
	}
	options, err := s.inspectMetadata(ctx, client, workspace, request.Section)
	return InspectionPage{Options: options}, err
}

func (s *Supervisor) inspectMetadata(ctx context.Context, client *protocolClient, workspace string, section InspectionSection) ([]InspectionOption, error) {
	switch section {
	case InspectHooks:
		result, err := s.lifecycleRequest(ctx, client, "hooks/list", map[string]any{"cwds": []string{workspace}})
		if err != nil {
			return nil, err
		}
		return projectHooks(result, workspace)
	case InspectFeatureFlags:
		result, err := s.lifecycleRequest(ctx, client, "experimentalFeature/list", map[string]any{
			"limit": maxFeatureFlags,
		})
		if err != nil {
			return nil, err
		}
		return projectFeatureFlags(result)
	case InspectWindowsReadiness:
		result, err := s.lifecycleRequest(ctx, client, "windowsSandbox/readiness", nil)
		if err != nil {
			return nil, err
		}
		return projectWindowsReadiness(result)
	case InspectPermissionProfiles:
		result, err := s.lifecycleRequest(ctx, client, "permissionProfile/list", map[string]any{
			"cwd":   workspace,
			"limit": maxInspectionRows,
		})
		if err != nil {
			return nil, err
		}
		return projectPermissionProfiles(result)
	case InspectConfigRequirements:
		result, err := s.lifecycleRequest(ctx, client, "configRequirements/read", nil)
		if err != nil {
			return nil, err
		}
		return projectConfigRequirements(result)
	case InspectModelProvider:
		result, err := s.lifecycleRequest(ctx, client, "modelProvider/capabilities/read", map[string]any{})
		if err != nil {
			return nil, err
		}
		return projectModelProviderCapabilities(result)
	case InspectModels:
		result, err := s.lifecycleRequest(ctx, client, "model/list", map[string]any{"limit": maxInspectionRows, "includeHidden": false})
		if err != nil {
			return nil, err
		}
		return projectInspectionModels(result)
	case InspectAccount, InspectUsage, InspectAccountTokens, InspectWorkspaceMessages:
		account, err := s.inspectAccount(ctx, client)
		if err != nil {
			return nil, err
		}
		if section == InspectAccount {
			return []InspectionOption{{ID: "account", Text: account.description()}}, nil
		}
		if account.Type != "chatgpt" {
			return nil, ErrInspectionNeedsAccount
		}
		if section == InspectWorkspaceMessages {
			result, err := s.lifecycleRequest(ctx, client, "account/workspaceMessages/read", nil)
			if err != nil {
				return nil, err
			}
			return projectWorkspaceMessages(result)
		}
		if section == InspectAccountTokens {
			result, err := s.lifecycleRequest(ctx, client, "account/usage/read", nil)
			if err != nil {
				return nil, err
			}
			return projectAccountTokens(result)
		}
		result, err := s.lifecycleRequest(ctx, client, "account/rateLimits/read", map[string]any{})
		if err != nil {
			return nil, err
		}
		return projectInspectionUsage(result)
	case InspectSkills:
		result, err := s.lifecycleRequest(ctx, client, "skills/list", map[string]any{"cwds": []string{workspace}, "forceReload": false})
		if err != nil {
			return nil, err
		}
		return projectInspectionSkills(result, workspace)
	case InspectSkillSettings:
		settings, err := s.currentSkillSettings(ctx, client, workspace)
		if err != nil {
			return nil, err
		}
		options := make([]InspectionOption, 0, len(settings))
		for _, setting := range settings {
			options = append(options, setting.option())
		}
		return options, nil
	case InspectSkillChoices:
		skills, err := s.currentSkillChoices(ctx, client, workspace)
		if err != nil {
			return nil, err
		}
		options := make([]InspectionOption, 0, len(skills))
		for _, skill := range skills {
			options = append(options, InspectionOption{ID: skill.id, Text: skill.input.Name})
		}
		return options, nil
	case InspectMCPStatus, InspectMCPResources:
		detail := "toolsAndAuthOnly"
		if section == InspectMCPResources {
			detail = "full"
		}
		result, err := s.lifecycleRequest(ctx, client, "mcpServerStatus/list", map[string]any{
			"limit":  maxInspectionRows,
			"detail": detail,
		})
		if err != nil {
			return nil, err
		}
		if section == InspectMCPResources {
			return projectMCPInventory(result, true)
		}
		return projectMCPStatus(result)
	case InspectMCP, InspectPlugins:
		result, err := s.lifecycleRequest(ctx, client, "config/read", map[string]any{"cwd": workspace, "includeLayers": false})
		if err != nil {
			return nil, err
		}
		return projectInspectionConfig(result, section)
	default:
		return nil, errInspectionResponse
	}
}
