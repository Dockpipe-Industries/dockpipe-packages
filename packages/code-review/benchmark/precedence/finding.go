package precedence

type Finding struct {
	Rule             string
	Line             int
	Arguments        []any
	Expected, Actual any
}
