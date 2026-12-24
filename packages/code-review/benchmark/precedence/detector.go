// Package precedence checks simple layered Go resolvers against declared policy.
package precedence

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

type Finding struct {
	Rule             string
	Line             int
	Arguments        []any
	Expected, Actual any
}

type Review struct {
	Function string
	Evidence string
	Status   string
	Probes   int
	Findings []Finding
}

// The two named layers are listed in descending priority. The last argument
// is always the fallback. Presence may be a pointer or a separate boolean.
var declaration = regexp.MustCompile(`^precedence: (\w+) > (\w+); zero=(keep|inherit)$`)

type reference struct {
	index int
	value any
}

type sample struct {
	value any
	set   bool
}

func domain(t types.Type) []any {
	switch t {
	case types.Typ[types.Bool]:
		return []any{false, true}
	case types.Typ[types.String]:
		return []any{"", "blue", "green", " "}
	case types.Typ[types.Int]:
		return []any{0, 1, -1, 2}
	}
	return nil
}

// Include a bounded set of values mentioned in the function, without
// depending on the option names or on a fixed vocabulary of sentinel values.
func withLiterals(body *ast.BlockStmt, values []any) []any {
	remaining := 4
	ast.Inspect(body, func(node ast.Node) bool {
		literal, ok := node.(*ast.BasicLit)
		if !ok || remaining == 0 || len(literal.Value) > 128 {
			return remaining > 0
		}
		value, valid := evaluate(literal, nil)
		if !valid || reflect.TypeOf(value) != reflect.TypeOf(values[0]) || slices.Contains(values, value) {
			return false
		}
		values = append(values, value)
		remaining--
		return false
	})
	return values
}

func ReviewSource(source string) ([]Review, error) {
	return ReviewWithTests(source, "")
}

func ReviewWithTests(source, tests string) ([]Review, error) {
	files := token.NewFileSet()
	file, err := parser.ParseFile(files, "resolver.go", source, parser.ParseComments)
	if err != nil {
		return nil, err
	}
	suite, err := parseSuite(files, file, tests)
	if err != nil {
		return nil, err
	}
	config := types.Config{}
	pkg, err := config.Check("resolver", files, []*ast.File{file}, nil)
	if err != nil {
		return nil, err
	}
	for _, name := range []string{"true", "false", "nil"} {
		if pkg.Scope().Lookup(name) != nil {
			return nil, fmt.Errorf("shadowed predeclared identifier: %s", name)
		}
	}
	var reviews []Review
	for _, decl := range file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Recv != nil || fn.Body == nil || fn.Name.Name == "init" || fn.Name.Name == "_" {
			continue
		}
		signature := pkg.Scope().Lookup(fn.Name.Name).Type().(*types.Signature)
		reviews = append(reviews, check(files, fn, signature, suite))
	}
	return reviews, nil
}

func check(files *token.FileSet, fn *ast.FuncDecl, sig *types.Signature, suite *testSuite) Review {
	skipped := Review{Function: fn.Name.Name, Status: "abstain", Evidence: "unsupported declaration or resolver body"}
	doc := strings.TrimSpace(fn.Doc.Text())
	params := sig.Params()
	pointers := params.Len() == 3
	if (!pointers && params.Len() != 5) || sig.Results().Len() != 1 || sig.TypeParams().Len() != 0 {
		return skipped
	}
	if sig.Results().At(0).Name() != "" {
		return skipped
	}
	result := sig.Results().At(0).Type()
	values := domain(result)
	if values == nil || params.At(params.Len()-1).Type() != result {
		return skipped
	}
	for i := 0; i < params.Len(); i++ {
		name := params.At(i).Name()
		if name == "" || name == "_" || name == "true" || name == "false" || name == "nil" {
			return skipped
		}
	}
	second := 2
	if pointers {
		second = 1
	}
	for _, i := range []int{0, second} {
		if pointers {
			if !types.Identical(params.At(i).Type(), types.NewPointer(result)) {
				return skipped
			}
		} else if params.At(i).Type() != result || params.At(i+1).Type() != types.Typ[types.Bool] {
			return skipped
		}
	}
	policy, evidence, ok := infer(fn.Name.Name, doc, params, values[0], suite)
	if !ok {
		skipped.Evidence = evidence
		return skipped
	}
	review := Review{Function: fn.Name.Name, Status: "clean", Evidence: evidence}
	probe := func(left, right sample, fallback any) bool {
		args := []any{left.value, left.set, right.value, right.set, fallback}
		if pointers {
			args = []any{nil, nil, fallback}
			for i, choice := range []sample{left, right} {
				if choice.set {
					args[i] = reference{i, choice.value}
				}
			}
		}
		env := map[string]any{"nil": nil, "true": true, "false": false}
		for i, arg := range args {
			env[params.At(i).Name()] = arg
		}
		actual, line, ok := execute(fn.Body.List, env)
		if !ok || line == 0 {
			return false
		}
		review.Probes++
		high, low := left, right
		if policy.reverse {
			high, low = low, high
		}
		expected, rule := resolve(high, low, fallback, values[0], policy.ignoreLeft)
		if actual != expected && len(review.Findings) == 0 {
			review.Status = "flagged"
			review.Findings = append(review.Findings, Finding{rule, files.Position(line).Line, args, expected, actual})
		}
		return true
	}
	// A finite set of tests need not describe exceptions outside those inputs.
	for _, row := range policy.assertions {
		if !probe(row.left, row.right, row.fallback) {
			return skipped
		}
	}
	if policy.assertionsOnly {
		return review
	}
	values = withLiterals(fn.Body, values)
	options := []sample{}
	for _, value := range values {
		options = append(options, sample{value, true})
		if !pointers || value == values[0] {
			options = append(options, sample{value, false})
		}
	}
	for _, left := range options {
		for _, right := range options {
			for _, fallback := range values {
				if !probe(left, right, fallback) {
					return skipped
				}
			}
		}
	}
	return review
}

func resolve(high, low sample, fallback, zero any, inherit bool) (any, string) {
	for i, option := range []sample{high, low} {
		if !option.set || (inherit && option.value == zero) {
			continue
		}
		if option.value == zero {
			return zero, "explicit-zero"
		}
		if i == 0 {
			return option.value, "higher-layer"
		}
		return option.value, "lower-layer"
	}
	return fallback, "fallback"
}

// Interpret only pure guards and returns. An unknown expression or an
// unsafe dereference invalidates the review, including earlier findings.
func execute(statements []ast.Stmt, env map[string]any) (any, token.Pos, bool) {
	for _, statement := range statements {
		switch node := statement.(type) {
		case *ast.ReturnStmt:
			if len(node.Results) == 1 {
				value, ok := evaluate(node.Results[0], env)
				return value, node.Pos(), ok
			}
		case *ast.IfStmt:
			if node.Init != nil {
				return nil, 0, false
			}
			value, ok := evaluate(node.Cond, env)
			if !ok {
				return nil, 0, false
			}
			var branch []ast.Stmt
			if value == true {
				branch = node.Body.List
			} else if node.Else != nil {
				branch = []ast.Stmt{node.Else}
			}
			if len(branch) > 0 {
				result, pos, valid := execute(branch, env)
				if !valid || pos != 0 {
					return result, pos, valid
				}
			}
		case *ast.BlockStmt:
			result, pos, valid := execute(node.List, env)
			if !valid || pos != 0 {
				return result, pos, valid
			}
		default:
			return nil, 0, false
		}
	}
	return nil, 0, true
}

func evaluate(expression ast.Expr, env map[string]any) (any, bool) {
	switch node := expression.(type) {
	case *ast.Ident:
		value, ok := env[node.Name]
		return value, ok
	case *ast.ParenExpr:
		return evaluate(node.X, env)
	case *ast.StarExpr:
		value, ok := evaluate(node.X, env)
		ref, valid := value.(reference)
		return ref.value, ok && valid
	case *ast.BasicLit:
		if node.Kind == token.STRING {
			value, err := strconv.Unquote(node.Value)
			return value, err == nil
		}
		if node.Kind == token.INT {
			value, err := strconv.ParseInt(node.Value, 0, 0)
			return int(value), err == nil
		}
	case *ast.UnaryExpr:
		if node.Op == token.NOT {
			value, ok := evaluate(node.X, env)
			return value == false, ok
		}
	case *ast.BinaryExpr:
		left, ok := evaluate(node.X, env)
		if !ok {
			return nil, false
		}
		if (node.Op == token.LAND && left == false) || (node.Op == token.LOR && left == true) {
			return left, true
		}
		right, ok := evaluate(node.Y, env)
		if !ok {
			return nil, false
		}
		switch node.Op {
		case token.LAND, token.LOR:
			return right, true
		case token.EQL, token.NEQ:
			return (left == right) == (node.Op == token.EQL), true
		}
	}
	return nil, false
}
