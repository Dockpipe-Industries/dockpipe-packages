package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

const (
	maxInspectionRows    = 64
	maxInspectionEfforts = 16
	maxInspectionNotices = 16
	inspectionDeadline   = 8 * time.Second
)

// InspectionSection identifies one explicitly requested native metadata read.
type InspectionSection string

const (
	InspectModels  InspectionSection = "models"
	InspectAccount InspectionSection = "account"
	InspectUsage   InspectionSection = "usage"
	InspectSkills  InspectionSection = "skills"
	InspectMCP     InspectionSection = "mcp"
	InspectPlugins InspectionSection = "plugins"
)

var (
	errInspectionResponse            = errors.New("codex inspection returned unsupported metadata")
	ErrInspectionNeedsAccount        = errors.New("codex usage inspection needs an existing ChatGPT account")
	ErrInspectionShutdownUnconfirmed = errors.New("codex inspection child termination could not be confirmed")
)

// Supported reports whether a section has a bounded native read projection.
func (s InspectionSection) Supported() bool {
	switch s {
	case InspectModels, InspectAccount, InspectUsage, InspectSkills, InspectMCP, InspectPlugins:
		return true
	default:
		return false
	}
}

// InspectionOption is the complete metadata projection allowed out of the adapter.
type InspectionOption struct {
	ID      string
	Text    string
	Efforts []string
}

// Inspect reads one section from a dedicated App Server child with an in-memory
// audit. The child receives only initialization and allowlisted read requests.
func Inspect(parent context.Context, executable, workspace string, section InspectionSection) ([]InspectionOption, error) {
	if _, valid := boundedLocalPath(workspace); !valid || !section.Supported() {
		return nil, errInspectionResponse
	}
	ctx, cancel := context.WithTimeout(parent, inspectionDeadline)
	defer cancel()

	launcher := HostLauncher{Executable: executable, Args: []string{"app-server", "--stdio"}, StableWire: true, inspectionOnly: true}
	deadlines := Deadlines{Startup: 3 * time.Second, Request: 4 * time.Second, Liveness: inspectionDeadline, Shutdown: time.Second, Kill: time.Second}
	initialization := InitializationConfig{
		SchemaVersion: "v2", RequiredCapabilities: []string{"stableV2"}, ClientName: "dockpipe-agents", ClientVersion: "0.1.0",
		Model: PinnedModel, ReasoningEffort: PinnedReasoningEffort, StableWire: true, inspectionOnly: true,
	}
	supervisor, err := New(providersession.SessionRef{Provider: "codex", SessionID: "inspection"}, launcher, deadlines, initialization)
	if err != nil {
		return nil, err
	}
	var options []InspectionOption
	err = supervisor.Start(ctx)
	if err == nil {
		options, err = supervisor.inspect(ctx, filepath.Clean(workspace), section)
	}
	shutdownCtx, stop := context.WithTimeout(context.Background(), 3*time.Second)
	defer stop()
	shutdownErr := supervisor.Shutdown(shutdownCtx)
	record := supervisor.ShutdownRecord()
	if !errors.Is(shutdownErr, ErrNotStarted) && (shutdownErr != nil || (record.ExitedAt.IsZero() && !record.NoChild)) {
		return nil, errors.Join(err, shutdownErr, ErrInspectionShutdownUnconfirmed)
	}
	if err != nil || shutdownErr != nil {
		return nil, errors.Join(err, shutdownErr)
	}
	return options, nil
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
		switch method {
		case "configWarning", "account/updated", "account/rateLimits/updated", "skills/changed":
			if json.Valid(raw) {
				return ""
			}
			return DisconnectMalformedEnvelope
		default:
			return DisconnectUnsupportedEvent
		}
	}
}

func (s *Supervisor) inspect(ctx context.Context, workspace string, section InspectionSection) ([]InspectionOption, error) {
	client, ready := s.lifecycleReady()
	if !ready {
		return nil, ErrLifecycleUnavailable
	}
	switch section {
	case InspectModels:
		result, err := s.lifecycleRequest(ctx, client, "model/list", map[string]any{"limit": maxInspectionRows, "includeHidden": false})
		if err != nil {
			return nil, err
		}
		return projectInspectionModels(result)
	case InspectAccount, InspectUsage:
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
