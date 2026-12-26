package appserversupervisor

// LifecyclePolicy is the caller's exact native-turn policy for every lifecycle
// operation. Model and reasoning must match the already selected effective
// policy; the remaining provider-private values must match a retained mapping.
// It deliberately has no full-access, shell, fallback, or network-enabled
// mode. AutoReview is an explicit caller assertion that must match the one
// retained native automatic-review mapping; it never changes sandbox policy.
type LifecyclePolicy struct {
	Workspace        string
	WritableRoots    []string
	Sandbox          string
	NetworkEnabled   bool
	ApprovalPolicy   string
	Reviewer         string
	Model            string
	ReasoningEffort  string
	ModelProvider    string
	FullAccess       bool
	AllowShell       bool
	AutoReview       bool
	FallbackModel    string
	FallbackProvider string
}
