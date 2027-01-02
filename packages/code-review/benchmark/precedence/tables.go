package precedence

import (
	"go/ast"
	"go/token"
	"go/types"
)

// lookup accepts only fields selected from the current range variable.
func (f *tableFields) lookup(expr ast.Expr) (any, bool) {
	selector, ok := expr.(*ast.SelectorExpr)
	if !ok || f == nil {
		return nil, false
	}

	id, ok := selector.X.(*ast.Ident)
	if !ok || f.suite.info.Uses[id] != f.variable {
		return nil, false
	}

	value, ok := f.values[selector.Sel.Name]

	return value, ok
}

// table extracts cases from a range loop. An unsupported row or assertion
// invalidates the table so that callers cannot infer policy from a subset.
func (s *testSuite) table(loop *ast.RangeStmt,
	tables map[types.Object]*ast.CompositeLit,
	env map[string]any,
	param, target types.Object,
	params *types.Tuple,
	zero any) ([]example, bool) {
	key, keyIsIdentifier := loop.Key.(*ast.Ident)
	variable, valueIsIdentifier := loop.Value.(*ast.Ident)
	if !keyIsIdentifier || key.Name != "_" || !valueIsIdentifier {
		return nil, false
	}

	if loop.Tok != token.DEFINE || len(loop.Body.List) == 0 {
		return nil, false
	}

	literal, _ := loop.X.(*ast.CompositeLit)
	if id, ok := loop.X.(*ast.Ident); ok {
		literal = tables[s.info.Uses[id]]
	}

	if literal == nil || len(literal.Elts) == 0 || len(literal.Elts) > 256 {
		return nil, false
	}

	slice, ok := s.info.TypeOf(literal).Underlying().(*types.Slice)
	if !ok {
		return nil, false
	}

	schema, ok := slice.Elem().Underlying().(*types.Struct)
	if !ok {
		return nil, false
	}

	fields := tableFields{suite: s, variable: s.info.Defs[variable]}
	statements := loop.Body.List
	if subtest, ok := statements[0].(*ast.ExprStmt); ok && len(statements) == 1 {
		body, receiver, valid := s.subtest(subtest, param, fields.variable)
		if !valid {
			return nil, false
		}

		statements, param = body, receiver
	}

	statement, valid := tableGuard(statements)
	if !valid {
		return nil, false
	}

	var rows []example

	for _, element := range literal.Elts {
		row, ok := element.(*ast.CompositeLit)
		if !ok {
			return nil, false
		}

		fields.values, ok = decodeFields(row, schema, env)
		if !ok {
			return nil, false
		}

		call, want, ok := s.assertion(statement, param, target, env, &fields)
		if !ok || len(call.Args) != params.Len() {
			return nil, false
		}

		result, ok := fields.example(call, want, zero)
		if !ok {
			return nil, false
		}

		rows = append(rows, result)
	}

	return rows, true
}

// subtest identifies the supported testing callback and its test parameter.
// It returns false if the callback cannot be tied to the enclosing test.
func (s *testSuite) subtest(stmt *ast.ExprStmt,
	param, variable types.Object) ([]ast.Stmt, types.Object, bool) {
	call, ok := stmt.X.(*ast.CallExpr)
	if !ok || len(call.Args) != 2 {
		return nil, nil, false
	}

	method, ok := call.Fun.(*ast.SelectorExpr)
	if !ok || method.Sel.Name != "Run" {
		return nil, nil, false
	}

	receiver, ok := method.X.(*ast.Ident)
	if !ok || s.info.Uses[receiver] != param {
		return nil, nil, false
	}

	label, ok := call.Args[0].(*ast.SelectorExpr)
	if !ok {
		return nil, nil, false
	}

	id, ok := label.X.(*ast.Ident)
	if !ok || s.info.Uses[id] != variable {
		return nil, nil, false
	}

	callback, ok := call.Args[1].(*ast.FuncLit)
	if !ok {
		return nil, nil, false
	}

	signature := s.info.TypeOf(callback).(*types.Signature)

	return callback.Body.List, signature.Params().At(0), true
}

// decodeFields maps a literal row to its schema and returns false when
// the field assignments or their values cannot be resolved.
func decodeFields(row *ast.CompositeLit,
	schema *types.Struct,
	env map[string]any) (map[string]any, bool) {
	values := map[string]any{}

	for i := 0; i < schema.NumFields(); i++ {
		field := schema.Field(i)

		switch field.Type() {
		case types.Typ[types.Bool]:
			values[field.Name()] = false
		case types.Typ[types.Int]:
			values[field.Name()] = 0
		case types.Typ[types.String]:
			values[field.Name()] = ""
		default:
			if _, ok := field.Type().(*types.Pointer); !ok {
				return nil, false
			}
			values[field.Name()] = nil
		}
	}

	for i, expr := range row.Elts {
		name := schema.Field(i).Name()
		if keyed, ok := expr.(*ast.KeyValueExpr); ok {
			name = keyed.Key.(*ast.Ident).Name
			expr = keyed.Value
		}

		if pointer, ok := expr.(*ast.UnaryExpr); ok && pointer.Op == token.AND {
			id, ok := pointer.X.(*ast.Ident)
			if !ok {
				return nil, false
			}

			value, known := env[id.Name]
			if !known {
				return nil, false
			}

			values[name] = address{id.Name, value}
			continue
		}

		value, ok := evaluate(expr, env)
		if !ok {
			return nil, false
		}

		values[name] = value
	}

	return values, true
}

// example reconstructs one resolver call from a table row and rejects
// unsupported arguments.
func (f *tableFields) example(call *ast.CallExpr, want, zero any) (example, bool) {
	args := make([]any, len(call.Args))

	for i, expr := range call.Args {
		value, ok := f.lookup(expr)
		if !ok {
			return example{}, false
		}

		args[i] = value
	}

	row := example{want: want, fallback: args[len(args)-1]}
	if len(args) == 5 {
		row.left = sample{args[0], args[1] == true}
		row.right = sample{args[2], args[3] == true}
		return row, true
	}

	for i, out := range []*sample{&row.left, &row.right} {
		out.value = zero
		if args[i] == nil {
			continue
		}

		pointer, ok := args[i].(address)
		if !ok || (i == 1 && args[0] == pointer) {
			return example{}, false
		}

		*out = sample{pointer.value, true}
	}

	return row, true
}

// A separate result declaration is equivalent to an if initializer only
// when nothing else runs between the call and the comparison.
func tableGuard(statements []ast.Stmt) (ast.Stmt, bool) {
	switch len(statements) {
	case 1:
		return statements[0], true
	case 2:
		assign, ok := statements[0].(*ast.AssignStmt)
		guard, valid := statements[1].(*ast.IfStmt)
		if !ok || !valid || guard.Init != nil {
			return nil, false
		}
		combined := *guard
		combined.Init = assign
		return &combined, true
	}

	return nil, false
}
