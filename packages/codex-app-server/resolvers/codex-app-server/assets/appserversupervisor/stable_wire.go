package appserversupervisor

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"slices"
)

const (
	approvalNeverPolicyRef      = "no-approvals"
	readOnlyPolicyRef           = "read-only"
	providerApprovalPolicyNever = "never"
	providerSandboxReadOnly     = "read-only"
)

// ErrReadOnlyVersion identifies a version mismatch before any turn is sent.
var ErrReadOnlyVersion = errors.New("Read-only mode requires Codex CLI 0.144.1. Check the installed version before retrying.")

var readOnlyLaunchOptions = []string{
	"-c", `sandbox_mode="read-only"`,
	"-c", `approval_policy="never"`,
	"-c", `web_search="disabled"`,
}

// Only Agents can bind each worker to a reviewed objective and access grant.
var delegationFeatures = []string{"multi_agent", "multi_agent_v2"}

var readOnlyDisabledFeatures = slices.Concat(delegationFeatures, []string{
	"apps", "goals", "hooks", "in_app_browser", "memories",
	"plugins", "remote_plugin", "skill_env_var_dependency_prompt", "skill_mcp_dependency_install",
})

func (s *Supervisor) verifyReadOnlyConfig(ctx context.Context, workspace string) error {
	return s.checkReadOnlyConfig(ctx, workspace, nil)
}

func (s *Supervisor) checkReadOnlyConfig(ctx context.Context, workspace string, review *LifecyclePolicy) error {
	if !s.initialization.StableWire {
		return errors.New("read-only policy requires the stable protocol")
	}
	if s.Initialization().ProviderVersion != "0.144.1" {
		return ErrReadOnlyVersion
	}
	client, ready := s.lifecycleReady()
	if !ready {
		return ErrLifecycleUnavailable
	}
	result, err := s.lifecycleRequest(ctx, client, "config/read", map[string]any{"cwd": workspace, "includeLayers": false})
	if err != nil {
		return err
	}
	var response struct {
		Config struct {
			Approval string                     `json:"approval_policy"`
			Sandbox  string                     `json:"sandbox_mode"`
			Search   string                     `json:"web_search"`
			Features map[string]*bool           `json:"features"`
			MCP      map[string]json.RawMessage `json:"mcp_servers"`
		} `json:"config"`
	}
	if json.Unmarshal(result, &response) != nil || response.Config.Approval != providerApprovalPolicyNever ||
		response.Config.Sandbox != providerSandboxReadOnly || response.Config.Search != "disabled" {
		return errors.New("Codex did not confirm the required read-only configuration")
	}
	if review != nil && !matchesDetachedReviewConfig(result, *review) {
		return errors.New("Codex did not confirm detached review settings")
	}
	for _, feature := range readOnlyDisabledFeatures {
		if enabled, found := response.Config.Features[feature]; !found || enabled == nil || *enabled {
			return errors.New("Codex did not confirm that external features are disabled")
		}
	}
	for _, server := range response.Config.MCP {
		var config struct {
			Enabled *bool `json:"enabled"`
		}
		if json.Unmarshal(server, &config) != nil || config.Enabled == nil || *config.Enabled {
			return errors.New("read-only policy does not allow configured MCP servers")
		}
	}
	return nil
}

// AgentLifecyclePolicy builds the native policy selected through Agents.
func AgentLifecyclePolicy(workspace, model, reasoning string, readOnly bool) (LifecyclePolicy, error) {
	policy, err := BaselineLifecyclePolicy(workspace, model, reasoning)
	if err != nil || !readOnly {
		return policy, err
	}
	policy.Sandbox = providerSandboxReadOnly
	policy.ApprovalPolicy = providerApprovalPolicyNever
	policy.WritableRoots = nil
	return policy, policy.validate()
}

func (p LifecyclePolicy) stableThreadParams() map[string]any {
	params := map[string]any{
		"cwd": p.Workspace, "sandbox": p.Sandbox, "approvalPolicy": p.ApprovalPolicy, "approvalsReviewer": p.Reviewer,
		"model": p.Model, "modelProvider": p.ModelProvider,
	}
	if p.Sandbox == providerSandboxWorkspaceWrite {
		params["config"] = map[string]any{
			"sandbox_workspace_write": map[string]any{
				"network_access": false, "writable_roots": p.WritableRoots,
				"exclude_slash_tmp": true, "exclude_tmpdir_env_var": true,
			},
		}
	}
	if p.Sandbox == providerSandboxReadOnly {
		// review/start inherits the thread's settings. A configured review
		// model would otherwise take precedence over the user's selection.
		params["config"] = map[string]any{
			"review_model":           p.Model,
			"model_reasoning_effort": p.ReasoningEffort,
		}
	}
	return params
}

func (p LifecyclePolicy) stableTurnParams() map[string]any {
	sandbox := map[string]any{"type": "readOnly", "networkAccess": false}
	if p.Sandbox == providerSandboxWorkspaceWrite {
		sandbox = map[string]any{
			"type": "workspaceWrite", "writableRoots": p.WritableRoots, "networkAccess": false,
			"excludeSlashTmp": true, "excludeTmpdirEnvVar": true,
		}
	}
	return map[string]any{
		"cwd": p.Workspace, "sandboxPolicy": sandbox, "approvalPolicy": p.ApprovalPolicy,
		"approvalsReviewer": p.Reviewer, "model": p.Model, "effort": p.ReasoningEffort,
	}
}

func checkStableThreadPolicy(result json.RawMessage, policy LifecyclePolicy, expectedThread string, recovering bool) DisconnectReason {
	var response struct {
		Cwd               string `json:"cwd"`
		ApprovalPolicy    string `json:"approvalPolicy"`
		ApprovalsReviewer string `json:"approvalsReviewer"`
		Model             string `json:"model"`
		ModelProvider     string `json:"modelProvider"`
		Sandbox           struct {
			Type                string   `json:"type"`
			WritableRoots       []string `json:"writableRoots"`
			NetworkAccess       bool     `json:"networkAccess"`
			ExcludeSlashTmp     bool     `json:"excludeSlashTmp"`
			ExcludeTmpdirEnvVar bool     `json:"excludeTmpdirEnvVar"`
		} `json:"sandbox"`
		Thread struct {
			ID     string          `json:"id"`
			Cwd    string          `json:"cwd"`
			Status json.RawMessage `json:"status"`
		} `json:"thread"`
	}
	if json.Unmarshal(result, &response) != nil || response.Thread.ID != expectedThread {
		return DisconnectCorrelationMismatch
	}
	if !filepath.IsAbs(response.Cwd) || !filepath.IsAbs(response.Thread.Cwd) ||
		filepath.Clean(response.Cwd) != policy.Workspace || filepath.Clean(response.Thread.Cwd) != policy.Workspace ||
		response.Model != policy.Model || response.ModelProvider != policy.ModelProvider ||
		response.ApprovalPolicy != policy.ApprovalPolicy || response.ApprovalsReviewer != policy.Reviewer || response.Sandbox.NetworkAccess {
		return DisconnectPolicyMismatch
	}
	if policy.Sandbox == providerSandboxReadOnly {
		if response.Sandbox.Type != "readOnly" || len(response.Sandbox.WritableRoots) != 0 {
			return DisconnectPolicyMismatch
		}
	} else if response.Sandbox.Type != "workspaceWrite" || (len(response.Sandbox.WritableRoots) != 0 && !slices.Equal(response.Sandbox.WritableRoots, policy.WritableRoots)) ||
		!response.Sandbox.ExcludeSlashTmp || !response.Sandbox.ExcludeTmpdirEnvVar {
		return DisconnectPolicyMismatch
	}
	if recovering && threadStatus(response.Thread.Status) != "idle" {
		return DisconnectUnsupportedLifecycle
	}
	return ""
}
