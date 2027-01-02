package precedence

import (
	"context"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"time"
)

// invoke runs the absolute REVIEW_PRECEDENCE_BIN with a ten-second deadline.
// The caller provides an exclusive directory and cleans up request.json and
// the mode-specific reply. Encoding, file, process (including timeout) and
// reply decoding errors are returned to the caller.
func invoke(folder, mode string, payload request, output any) error {
	tool := os.Getenv("REVIEW_PRECEDENCE_BIN")
	if !filepath.IsAbs(tool) {
		return fmt.Errorf("missing absolute REVIEW_PRECEDENCE_BIN")
	}

	input := filepath.Join(folder, "request.json")
	path := filepath.Join(folder, mode+".json")
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}

	if err := os.WriteFile(input, data, 0600); err != nil {
		return err
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if detail, err := exec.CommandContext(ctx, tool, mode, input, path).CombinedOutput(); err != nil {
		return fmt.Errorf("PipeLang %s: %w: %s", mode, err, detail)
	}

	data, err = os.ReadFile(path)
	if err != nil {
		return err
	}

	return json.Unmarshal(data, output)
}

// scalar decodes a wire value and returns an error for an unknown kind
// or an invalid integer or boolean.
func scalar(kind, value string) (any, error) {
	switch kind {
	case "int":
		return strconv.Atoi(value)
	case "bool":
		return strconv.ParseBool(value)
	case "string":
		return value, nil
	}

	return nil, fmt.Errorf("unsupported scalar %q", kind)
}

// arguments reconstructs a pointer or explicit-presence call from a probe.
// It returns the first scalar conversion error without a partial argument list.
func (row inputs) arguments(facts sourceFacts) ([]any, error) {
	left, err := scalar(facts.Kind, row.Left)
	if err != nil {
		return nil, err
	}

	right, err := scalar(facts.Kind, row.Right)
	if err != nil {
		return nil, err
	}

	fallback, err := scalar(facts.Kind, row.Fallback)
	if err != nil {
		return nil, err
	}

	if !facts.Nullable {
		return []any{left, row.LeftSet, right, row.RightSet, fallback}, nil
	}

	args := []any{nil, nil, fallback}
	if row.LeftSet {
		args[0] = reference{0, left}
	}

	if row.RightSet {
		args[1] = reference{1, right}
	}

	return args, nil
}

// Both calls are bound to the same parsed function and immutable evidence.
// The adapter evaluates only the requested inputs, never the supplied program.
func exchange(files *token.FileSet,
	fn *ast.FuncDecl,
	params *types.Tuple,
	facts sourceFacts) (Review, error) {
	folder, err := os.MkdirTemp("", "precedence-")
	if err != nil {
		return Review{}, err
	}

	defer os.RemoveAll(folder)
	payload := request{facts, []observation{}}
	var plan struct{ Probes []inputs }
	if err := invoke(folder, "plan", payload, &plan); err != nil {
		return Review{}, err
	}

	for _, row := range plan.Probes {
		args, err := row.arguments(facts)
		if err != nil {
			return Review{}, err
		}

		env := map[string]any{"nil": nil, "true": true, "false": false}

		for i, arg := range args {
			env[params.At(i).Name()] = arg
		}

		actual, line, ok := execute(fn.Body.List, env)
		seen := observation{}
		if ok && line.IsValid() {
			seen = observation{files.Position(line).Line, fmt.Sprint(actual)}
		}

		payload.Observations = append(payload.Observations, seen)
	}

	var answer verdict
	if err := invoke(folder, "judge", payload, &answer); err != nil {
		return Review{}, err
	}

	review := Review{Function: facts.Name, Evidence: answer.Evidence, Status: answer.Status, Probes: answer.Probes}

	for _, finding := range answer.Findings {
		if finding.Index < 0 || finding.Index >= len(plan.Probes) {
			return Review{}, fmt.Errorf("invalid witness index")
		}

		args, err := plan.Probes[finding.Index].arguments(facts)
		if err != nil {
			return Review{}, err
		}

		expected, err := scalar(facts.Kind, finding.Expected)
		if err != nil {
			return Review{}, err
		}

		actual, err := scalar(facts.Kind, finding.Actual)
		if err != nil {
			return Review{}, err
		}

		review.Findings = append(review.Findings, Finding{finding.Rule, finding.Line, args, expected, actual})
	}

	return review, nil
}
