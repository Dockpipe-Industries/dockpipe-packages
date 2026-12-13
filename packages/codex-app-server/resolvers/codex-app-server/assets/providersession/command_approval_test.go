package providersession

import "testing"

func TestCommandApprovalAcceptsOnlySupportedNeutralDecisionSets(t *testing.T) {
	for _, test := range []struct {
		name   string
		values []string
		valid  bool
	}{
		{name: "deny-only", values: []string{DecisionDeny}, valid: true},
		{name: "one-time", values: []string{DecisionApprove, DecisionDeny}, valid: true},
		{name: "approve-only", values: []string{DecisionApprove}},
		{name: "reversed", values: []string{DecisionDeny, DecisionApprove}},
		{name: "duplicate", values: []string{DecisionDeny, DecisionDeny}},
	} {
		t.Run(test.name, func(t *testing.T) {
			request := ApprovalRequest{
				Correlation: decisionCorrelation(), Reason: ApprovalReasonCommandExecution, AllowedDecisions: test.values,
			}
			if err := request.Validate(); (err == nil) != test.valid {
				t.Fatalf("decision set %v validation = %v", test.values, err)
			}
			if len(test.values) == 1 && test.valid {
				decision := ApprovalDecision{Correlation: request.Correlation, Decision: DecisionApprove}
				if err := decision.ValidateFor(request); err == nil {
					t.Fatal("deny-only command accepted approval")
				}
			}
		})
	}
}
