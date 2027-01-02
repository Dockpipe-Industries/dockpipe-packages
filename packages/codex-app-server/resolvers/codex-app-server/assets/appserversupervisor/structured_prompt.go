package appserversupervisor

import (
	"context"
	"encoding/json"
)

// ValidReviewSchema admits only bounded object schemas on isolated review requests.
// The caller owns the schema and independently validates the returned content.
func ValidReviewSchema(schema string) bool {
	if !promptOnlyReview() || !ephemeralReviewRequested() || len(schema) == 0 || len(schema) > 12288 {
		return false
	}

	var root struct {
		Type                 string `json:"type"`
		AdditionalProperties *bool  `json:"additionalProperties"`
	}
	return json.Unmarshal([]byte(schema), &root) == nil && root.Type == "object" &&
		root.AdditionalProperties != nil && !*root.AdditionalProperties
}

// StartStructuredPromptWithClaim sends a transient schema only on the stable read-only review turn.
func (s *Supervisor) StartStructuredPromptWithClaim(ctx context.Context,
	reference LifecycleReference,
	policy LifecyclePolicy,
	prompt string,
	schema string,
	beforeWrite func() error,
) (LifecycleReference, error) {
	if !s.initialization.StableWire || policy.Sandbox != providerSandboxReadOnly ||
		!validTransientPrompt(prompt) || !ValidReviewSchema(schema) {
		return LifecycleReference{}, s.rejectLifecycle(DisconnectLifecycleRejected)
	}

	input := turnStartInput{
		items:        promptImageItems(prompt, InlineImages{}),
		outputSchema: json.RawMessage(schema),
	}
	return s.startTurn(ctx, reference, policy, input, beforeWrite)
}
