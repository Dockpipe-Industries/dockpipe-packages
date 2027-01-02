package precedence

import (
	"go/ast"
	"go/token"
	"strconv"
)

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

// evaluate interprets a supported expression using the local bindings.
// A false result means the expression could not be evaluated.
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
