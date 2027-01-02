package precedence

type verdict struct {
	Status, Evidence string
	Probes           int
	Findings         []struct {
		Index, Line            int
		Rule, Expected, Actual string
	}
}
