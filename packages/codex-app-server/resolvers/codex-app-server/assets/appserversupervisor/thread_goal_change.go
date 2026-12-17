package appserversupervisor

// ThreadGoalChange binds a metadata change to the exact inspected goal.
// An empty Expected requires the selected thread to have no goal.
type ThreadGoalChange struct {
	Thread       string
	Expected     string
	Action       string
	Objective    string
	BudgetAction string
	TokenBudget  int64
}
