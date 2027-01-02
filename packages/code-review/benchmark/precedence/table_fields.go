package precedence

import (
	"go/types"
)

type tableFields struct {
	suite    *testSuite
	variable types.Object
	values   map[string]any
}
