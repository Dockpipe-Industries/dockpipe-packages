package precedence

import (
	"go/ast"
	"go/types"
)

type testSuite struct {
	file *ast.File
	info types.Info
	pkg  *types.Package
}
