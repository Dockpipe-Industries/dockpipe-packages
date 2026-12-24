package precedence

import (
	"fmt"
	"go/types"
)

type priority struct {
	assertionsOnly          bool
	reverse                 bool
	assertions              []example
	ignoreLeft, ignoreRight bool
}

type example struct {
	left, right    sample
	fallback, want any
}

// Keep both asymmetric zero policies as competitors. Observing only one
// explicit zero must not silently decide the other layer's semantics.
func (p priority) matches(row example, zero any) bool {
	left, right := row.left, row.right
	if p.ignoreLeft && left.value == zero {
		left.set = false
	}
	if p.ignoreRight && right.value == zero {
		right.set = false
	}
	if p.reverse {
		left, right = right, left
	}
	expected, _ := resolve(left, right, row.fallback, zero, false)
	return expected == row.want
}

func infer(name, doc string, params *types.Tuple, zero any, suite *testSuite) (priority, string, bool) {
	second := 1
	if params.Len() == 5 {
		second = 2
	}
	left, right := params.At(0).Name(), params.At(second).Name()
	fallback := params.At(params.Len() - 1).Name()
	legacy := declaration.FindStringSubmatch(doc)
	if legacy == nil && second == 2 {
		for _, i := range []int{0, 2} {
			value := params.At(i).Name()
			flag := params.At(i + 1).Name()
			if flag != value+"Set" && flag != value+"Present" && flag != value+"OK" {
				return priority{}, "ambiguous presence flags", false
			}
		}
	}
	rows, valid := suite.examples(name, params, zero)
	if !valid {
		return priority{}, "unsupported test use", false
	}
	if doc == "" && !coversLayers(rows, zero) {
		return priority{}, "missing layer or fallback evidence", false
	}
	var candidates []priority
	for _, reverse := range []bool{false, true} {
		high, low := left, right
		if reverse {
			high, low = right, left
		}
		for _, ignoreLeft := range []bool{false, true} {
			for _, ignoreRight := range []bool{false, true} {
				option := priority{reverse: reverse, ignoreLeft: ignoreLeft, ignoreRight: ignoreRight}
				if !option.matchesDocs(name, doc, legacy, high, low, fallback, second == 1, zero) {
					continue
				}
				consistent := true
				for _, row := range rows {
					if !option.matches(row, zero) {
						consistent = false
						break
					}
				}
				if consistent {
					candidates = append(candidates, option)
				}
			}
		}
	}
	if len(candidates) != 1 {
		return priority{}, fmt.Sprintf("%d compatible policies", len(candidates)), false
	}
	chosen := candidates[0]
	if chosen.ignoreLeft != chosen.ignoreRight {
		return priority{}, "mixed zero policy", false
	}
	high, low := left, right
	if chosen.reverse {
		high, low = right, left
	}
	alternative := chosen
	alternative.ignoreLeft = !chosen.ignoreLeft
	alternative.ignoreRight = !chosen.ignoreRight
	chosen.assertions = rows
	chosen.assertionsOnly = alternative.matchesDocs(name, doc, legacy, high, low, fallback, second == 1, zero)
	basis := "tests"
	if doc != "" {
		basis = "documentation"
		if legacy != nil {
			basis = "legacy annotation"
		}
		if len(rows) > 0 {
			basis += " and tests"
		}
	}
	reason := fmt.Sprintf("%s (%d assertions): %s before %s then %s, ignore zero=%t", basis, len(rows), high, low, fallback, chosen.ignoreLeft)
	return chosen, reason, true
}

func coversLayers(rows []example, zero any) bool {
	var first, second, neither, collision bool
	for _, row := range rows {
		switch {
		case !row.left.set && !row.right.set:
			neither = neither || row.fallback != zero
		case !row.left.set:
			second = second || row.right.value != zero && row.right.value != row.fallback
		case !row.right.set:
			first = first || row.left.value != zero && row.left.value != row.fallback
		default:
			collision = collision || row.left.value != row.right.value
		}
	}
	return first && second && neither && collision
}
