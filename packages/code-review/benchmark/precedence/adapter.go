// Package precedence adapts Go syntax and types to the shared PipeLang reviewer.
package precedence

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"reflect"
	"strings"
	"unicode/utf8"
)

type reference struct {
	index int
	value any
}

type sample struct {
	value any
	set   bool
}

type example struct {
	left, right    sample
	fallback, want any
}

func goZero(t types.Type) (any, bool) {
	switch t {
	case types.Typ[types.Bool]:
		return false, true
	case types.Typ[types.Int]:
		return 0, true
	case types.Typ[types.String]:
		return "", true
	}
	return nil, false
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
		facts := extract(fn, signature, suite)
		review, err := exchange(files, fn, signature.Params(), facts)
		if err != nil {
			return nil, err
		}
		reviews = append(reviews, review)
	}
	return reviews, nil
}

func extract(fn *ast.FuncDecl, sig *types.Signature, suite *testSuite) sourceFacts {
	facts := sourceFacts{
		Name:          fn.Name.Name,
		Documentation: strings.Join(strings.Fields(fn.Doc.Text()), " "),
		Gap:           "unsupported Go declaration",
		Literals:      []string{},
		Examples:      []assertion{},
	}
	params := sig.Params()
	pointers := params.Len() == 3
	if (!pointers && params.Len() != 5) || sig.Results().Len() != 1 || sig.TypeParams().Len() != 0 {
		return facts
	}
	if sig.Results().At(0).Name() != "" {
		return facts
	}
	result := sig.Results().At(0).Type()
	zero, valid := goZero(result)
	if !valid || params.At(params.Len()-1).Type() != result {
		return facts
	}
	for i := 0; i < params.Len(); i++ {
		name := params.At(i).Name()
		if name == "" || name == "_" || name == "true" || name == "false" || name == "nil" {
			return facts
		}
	}
	second := 2
	if pointers {
		second = 1
	}
	for _, i := range []int{0, second} {
		if pointers {
			if !types.Identical(params.At(i).Type(), types.NewPointer(result)) {
				return facts
			}
		} else if params.At(i).Type() != result || params.At(i+1).Type() != types.Typ[types.Bool] {
			return facts
		}
	}

	facts.First = params.At(0).Name()
	facts.Second = params.At(second).Name()
	facts.DefaultName = params.At(params.Len() - 1).Name()
	facts.Kind = result.String()
	facts.Nullable = pointers
	if !pointers {
		facts.FirstFlag = params.At(1).Name()
		facts.SecondFlag = params.At(3).Name()
	}
	rows, supported := suite.examples(facts.Name, params, zero)
	if !supported {
		facts.Gap = "unsupported test use"
		return facts
	}
	for _, row := range rows {
		arguments := inputs{fmt.Sprint(row.left.value), row.left.set, fmt.Sprint(row.right.value), row.right.set, fmt.Sprint(row.fallback)}
		if !utf8.ValidString(arguments.Left) || !utf8.ValidString(arguments.Right) ||
			!utf8.ValidString(arguments.Fallback) || !utf8.ValidString(fmt.Sprint(row.want)) {
			facts.Gap = "non-UTF-8 Go string"
			return facts
		}
		facts.Examples = append(facts.Examples, assertion{arguments, fmt.Sprint(row.want)})
	}
	facts.Gap = ""
	ast.Inspect(fn.Body, func(node ast.Node) bool {
		literal, ok := node.(*ast.BasicLit)
		if ok {
			value, known := evaluate(literal, nil)
			if known && reflect.TypeOf(value) == reflect.TypeOf(zero) {
				text := fmt.Sprint(value)
				if !utf8.ValidString(text) {
					facts.Gap = "non-UTF-8 Go string"
					return false
				}
				facts.Literals = append(facts.Literals, text)
			}
		}
		return true
	})
	return facts
}
