package precedence

import (
	"fmt"
	"strings"
)

// Consume the entire comment, keeping Go identifiers case sensitive.
// Unknown qualifications invalidate the match even after a valid clause.
func (p priority) matchesDocs(name, doc string, legacy []string, high, low, fallback string, pointers bool, zero any) bool {
	if doc == "" {
		return true
	}
	if legacy != nil {
		return legacy[1] == high && legacy[2] == low && p.ignoreLeft == p.ignoreRight && p.ignoreLeft == (legacy[3] == "inherit")
	}
	text := strings.Join(strings.Fields(doc), " ")
	for _, id := range []string{name, high, low, fallback} {
		text = strings.ReplaceAll(text, "`"+id+"`", id)
	}
	text = strings.TrimSuffix(text, ".")
	if !strings.HasPrefix(text, name+" ") {
		return false
	}
	text = strings.TrimPrefix(text, name+" ")
	if pointers && !p.ignoreLeft && !p.ignoreRight {
		switch text {
		case fmt.Sprintf("returns the first non-nil value from %s and %s, or %s if both are nil", high, low, fallback),
			fmt.Sprintf("returns %s if non-nil, otherwise %s if non-nil, otherwise %s", high, low, fallback),
			fmt.Sprintf("returns the first non-nil value in order: %s, %s, then %s", high, low, fallback):
			return true
		}
	}
	orders := []string{
		fmt.Sprintf("prefers %s over %s and falls back to %s", high, low, fallback),
		fmt.Sprintf("uses %s first, then %s, then %s", high, low, fallback),
		fmt.Sprintf("checks %s before %s, falling back to %s", high, low, fallback),
		fmt.Sprintf("uses %s in preference to %s, with %s as the default", high, low, fallback),
		fmt.Sprintf("resolves values in descending order of priority: %s, %s, %s", high, low, fallback),
		fmt.Sprintf("resolves the value. %s takes precedence over %s. If neither is set, it returns %s", high, low, fallback),
		fmt.Sprintf("uses %s as the fallback. %s overrides %s", fallback, high, low),
	}
	for _, order := range orders {
		if text == order {
			return true
		}
		rest, ok := strings.CutPrefix(text, order+". ")
		if ok && p.ignoreLeft == p.ignoreRight && matchZero(rest, zero, p.ignoreLeft) {
			return true
		}
	}
	return false
}

func matchZero(text string, zero any, ignore bool) bool {
	if ignore {
		switch text {
		case "Zero values are ignored", "A zero value counts as unset", "Zero values mean unset":
			return true
		}
		switch zero.(type) {
		case bool:
			return text == "False counts as unset"
		case string:
			return text == "Empty strings are skipped" || text == "An empty string counts as unset"
		}
		return false
	}
	switch text {
	case "Explicit zero values are preserved", "A zero value is a valid override", "Zero values count as set":
		return true
	}
	switch zero.(type) {
	case bool:
		return text == "An explicit false counts as set"
	case string:
		return text == "An empty string is a valid override" || text == "Empty strings count as set"
	}
	return false
}
