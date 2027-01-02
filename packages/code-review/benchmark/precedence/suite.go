package precedence

import (
	"fmt"
	"go/ast"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"strings"
	"sync"
	"unicode"
	"unicode/utf8"
)

// Load only the installed standard library's testing package. Never run
// reviewed code or resolve third-party dependencies.
var testingPackage = sync.OnceValues(func() (*types.Package, error) {
	return importer.Default().Import("testing")
})

// Import permits only the installed testing package and returns any load error.
func (localImporter) Import(path string) (*types.Package, error) {
	if path != "testing" {
		return nil, fmt.Errorf("unsupported import %q", path)
	}

	return testingPackage()
}

// parseSuite parses tests and type-checks them with src in the same file set.
// Empty tests return a nil suite and no error. Syntax errors, imports other
// than testing, type errors and package declarations that shadow nil, true
// or false prevent the suite from being used.
func parseSuite(files *token.FileSet, src *ast.File, tests string) (*testSuite, error) {
	if tests == "" {
		return nil, nil
	}

	file, err := parser.ParseFile(files, "resolver_test.go", tests, parser.ParseComments)
	if err != nil {
		return nil, err
	}

	suite := &testSuite{file: file, info: types.Info{
		Uses:  map[*ast.Ident]types.Object{},
		Defs:  map[*ast.Ident]types.Object{},
		Types: map[ast.Expr]types.TypeAndValue{},
	}}
	config := types.Config{Importer: localImporter{}}
	suite.pkg, err = config.Check("resolver", files, []*ast.File{src, file}, &suite.info)
	if err != nil {
		return nil, err
	}

	for _, name := range []string{"nil", "true", "false"} {
		if suite.pkg.Scope().Lookup(name) != nil {
			return nil, fmt.Errorf("shadowed builtin %s", name)
		}
	}

	return suite, nil
}

// examples collects evidence for the named function. A nil suite supplies
// no evidence. A false result means callers cannot rely on a partial sample.
func (s *testSuite) examples(name string, params *types.Tuple, zero any) ([]example, bool) {
	if s == nil {
		return nil, true
	}

	target := s.pkg.Scope().Lookup(name)
	remaining := 0

	for _, obj := range s.info.Uses {
		if obj == target {
			remaining++
		}
	}

	var rows []example

	for _, decl := range s.file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Recv != nil || fn.Body == nil || !strings.HasPrefix(fn.Name.Name, "Test") {
			continue
		}

		suffix, _ := utf8.DecodeRuneInString(strings.TrimPrefix(fn.Name.Name, "Test"))
		if unicode.IsLower(suffix) {
			continue
		}

		sig := s.pkg.Scope().Lookup(fn.Name.Name).Type().(*types.Signature)
		if sig.Params().Len() != 1 || sig.Results().Len() != 0 || sig.TypeParams().Len() != 0 {
			continue
		}

		param := sig.Params().At(0)
		if param.Type().String() != "*testing.T" {
			continue
		}

		env := map[string]any{"nil": nil, "true": true, "false": false}
		tables := make(map[types.Object]*ast.CompositeLit)

		for _, stmt := range fn.Body.List {
			if loop, ok := stmt.(*ast.RangeStmt); ok {
				examples, valid := s.table(loop, tables, env, param, target, params, zero)
				if !valid {
					break
				}

				rows = append(rows, examples...)
				remaining--
				continue
			}

			if assignment, ok := stmt.(*ast.AssignStmt); ok && assignment.Tok == token.DEFINE && len(assignment.Lhs) == 1 && len(assignment.Rhs) == 1 {
				id, ok := assignment.Lhs[0].(*ast.Ident)
				if literal, composite := assignment.Rhs[0].(*ast.CompositeLit); composite && ok {
					tables[s.info.Defs[id]] = literal
					continue
				}

				value, known := evaluate(assignment.Rhs[0], env)
				if !ok || !known || id.Name == "_" {
					break
				}

				env[id.Name] = value
				continue
			}

			call, want, ok := s.assertion(stmt, param, target, env, nil)
			if !ok {
				break
			}

			row, ok := readExample(call, want, params, env, zero)
			if !ok {
				return nil, false
			}

			rows = append(rows, row)
			remaining--
		}
	}

	return rows, remaining == 0
}

// assertion matches a supported test guard against the target function.
// It returns false when the call or expected value cannot be established.
func (s *testSuite) assertion(stmt ast.Stmt,
	param, target types.Object,
	env map[string]any,
	fields *tableFields) (*ast.CallExpr, any, bool) {
	guard, ok := stmt.(*ast.IfStmt)
	if !ok || guard.Else != nil || len(guard.Body.List) != 1 {
		return nil, nil, false
	}

	check, ok := guard.Cond.(*ast.BinaryExpr)
	if !ok || check.Op != token.NEQ {
		return nil, nil, false
	}

	expression := check.X
	if guard.Init != nil {
		assignment, valid := guard.Init.(*ast.AssignStmt)
		if !valid || assignment.Tok != token.DEFINE || len(assignment.Lhs) != 1 || len(assignment.Rhs) != 1 {
			return nil, nil, false
		}

		id, declared := assignment.Lhs[0].(*ast.Ident)
		result, compared := check.X.(*ast.Ident)
		if !declared || !compared || result.Name != id.Name {
			return nil, nil, false
		}

		if _, shadows := env[id.Name]; shadows {
			return nil, nil, false
		}

		expression = assignment.Rhs[0]
	}

	call, ok := expression.(*ast.CallExpr)
	if !ok {
		return nil, nil, false
	}

	id, ok := call.Fun.(*ast.Ident)
	if !ok || s.info.Uses[id] != target {
		return nil, nil, false
	}

	failure, ok := guard.Body.List[0].(*ast.ExprStmt)
	if !ok {
		return nil, nil, false
	}

	report, ok := failure.X.(*ast.CallExpr)
	if !ok {
		return nil, nil, false
	}

	method, ok := report.Fun.(*ast.SelectorExpr)
	if !ok || (method.Sel.Name != "Fatal" && method.Sel.Name != "Error" && method.Sel.Name != "Errorf" && method.Sel.Name != "Fatalf") {
		return nil, nil, false
	}

	receiver, ok := method.X.(*ast.Ident)
	if !ok || s.info.Uses[receiver] != param {
		return nil, nil, false
	}

	for _, arg := range report.Args {
		if _, ok := arg.(*ast.BasicLit); !ok {
			if _, simple := arg.(*ast.Ident); simple {
				continue
			}

			if _, ok := fields.lookup(arg); ok {
				continue
			}

			return nil, nil, false
		}
	}

	if fields != nil {
		want, ok := fields.lookup(check.Y)
		return call, want, ok
	}

	want, ok := evaluate(check.Y, env)

	return call, want, ok
}

// readExample decodes a call and its expected result. It rejects unsupported
// arguments, including aliased pointer inputs, instead of guessing their values.
func readExample(call *ast.CallExpr,
	want any,
	params *types.Tuple,
	env map[string]any,
	zero any) (example, bool) {
	args := call.Args
	if len(args) == 3 {
		left, first := args[0].(*ast.UnaryExpr)
		right, second := args[1].(*ast.UnaryExpr)
		if first && second {
			a, okA := left.X.(*ast.Ident)
			b, okB := right.X.(*ast.Ident)
			if !okA || !okB || a.Name == b.Name {
				return example{}, false
			}
		}
	}

	if len(args) != params.Len() {
		return example{}, false
	}

	row := example{want: want}
	var ok bool
	row.fallback, ok = evaluate(args[len(args)-1], env)
	if !ok {
		return example{}, false
	}

	for i, out := range []*sample{&row.left, &row.right} {
		if len(args) == 3 {
			if id, ok := args[i].(*ast.Ident); ok && id.Name == "nil" && env["nil"] == nil {
				out.value = zero
				continue
			}

			addr, ok := args[i].(*ast.UnaryExpr)
			if !ok || addr.Op != token.AND {
				return example{}, false
			}

			value, known := evaluate(addr.X, env)
			if !known {
				return example{}, false
			}

			*out = sample{value, true}
		} else {
			value, known := evaluate(args[2*i], env)
			present, valid := evaluate(args[2*i+1], env)
			if !known || !valid {
				return example{}, false
			}

			*out = sample{value, present == true}
		}
	}

	return row, true
}
