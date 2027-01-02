package precedence

import (
	"fmt"
	"go/format"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// resolver generates a synthetic Go resolver with the requested presence
// representation, zero policy, source order and optional defect.
func resolver(kind string, pointer, inherit, reverse bool, mutation string) string {
	zero := map[string]string{"bool": "false", "string": `""`, "int": "0"}[kind]
	args := fmt.Sprintf("cli %s, supplied bool, file %s, loaded bool, base %s", kind, kind, kind)
	high := layer{"cli", "cli", "supplied"}
	low := layer{"file", "file", "loaded"}
	if pointer {
		args = fmt.Sprintf("cli, file *%s, base %s", kind, kind)
		high = layer{"cli", "*cli", "cli != nil"}
		low = layer{"file", "*file", "file != nil"}
	}

	if reverse {
		high, low = low, high
	}

	policy := "keep"
	if inherit {
		policy = "inherit"
	}

	header := fmt.Sprintf("// precedence: %s > %s; zero=%s\nfunc choose(%s) %s {\n", high.name, low.name, policy, args, kind)
	if inherit != (mutation == "zero") {
		high.available += " && " + high.value + " != " + zero
	}

	if inherit {
		low.available += " && " + low.value + " != " + zero
	}

	if mutation == "order" {
		high, low = low, high
	}

	fallback := "base"
	if mutation == "fallback" {
		fallback = zero
	}

	if mutation == "presence" {
		high.available = "(" + high.available + ") || " + high.value + " != " + zero
	}

	var body strings.Builder
	fmt.Fprintf(&body, "if %s {\n return %s\n}\n", high.available, high.value)
	if mutation != "skip" {
		fmt.Fprintf(&body, "if %s {\n return %s\n}\n", low.available, low.value)
	}

	return header + body.String() + "return " + fallback + "\n}\n"
}

// literal renders a witness argument as Go source, preserving nil and pointer values.
func literal(value any) string {
	if ref, ok := value.(reference); ok {
		return fmt.Sprintf("address(%#v)", ref.value)
	}

	if value == nil {
		return "nil"
	}

	return fmt.Sprintf("%#v", value)
}

// call builds an invocation of a generated resolver from its witness arguments.
func call(name string, args []any) string {
	var literals []string

	for _, arg := range args {
		literals = append(literals, literal(arg))
	}

	return name + "(" + strings.Join(literals, ", ") + ")"
}

// TestCompiledGoWitnesses uses the Go toolchain to replay reported counterexamples
// against synthetic controls and mutants. It requires the verified policy
// executable selected by REVIEW_PRECEDENCE_BIN.
func TestCompiledGoWitnesses(t *testing.T) {
	var fixtures, checks strings.Builder
	fixtures.WriteString("package main\nfunc address[T any](value T) *T { return &value }\n")
	controls, mutants, probes := 0, 0, 0

	for _, kind := range []string{"bool", "int", "string"} {
		for _, pointer := range []bool{true, false} {
			for _, inherit := range []bool{false, true} {
				for _, reverse := range []bool{false, true} {
					good := resolver(kind, pointer, inherit, reverse, "")
					baseline := fmt.Sprintf("baseline%d", controls)
					fixtures.WriteString(strings.Replace(good, "choose", baseline, 1))

					for _, mutation := range []string{"", "zero", "order", "skip", "fallback", "presence"} {
						if mutation == "presence" && pointer {
							// A nil pointer cannot carry a stale payload.
							continue
						}

						body := resolver(kind, pointer, inherit, reverse, mutation)
						reviews, err := ReviewSource("package sample\n" + body)
						if err != nil || len(reviews) != 1 {
							t.Fatalf("%v\n%s", err, body)
						}

						review := reviews[0]
						probes += review.Probes
						// Both forms of Go documentation must deliver the same facts
						// to the shared reviewer, including its witness location.
						order := "choose prefers cli over file and falls back to base."
						if reverse {
							order = "choose uses file first, then cli, then base."
						}

						zero := "Explicit zero values are preserved."
						if inherit {
							zero = "Zero values are ignored."
						}

						_, function, _ := strings.Cut(body, "\n")
						function = strings.NewReplacer("supplied", "cliSet", "loaded", "filePresent").Replace(function)
						plain, err := ReviewSource("package sample\n// " + order + " " + zero + "\n" + function)
						if err != nil || len(plain) != 1 || review.Status != plain[0].Status ||
							!reflect.DeepEqual(review.Findings, plain[0].Findings) {
							t.Fatalf("Go comment transport mismatch: %v %v %v", err, review, plain)
						}

						if review.Status == "clean" {
							controls++
							continue
						}

						if review.Status != "flagged" || len(review.Findings) != 1 {
							t.Fatalf("unexpected adapter result: %+v", review)
						}

						finding := review.Findings[0]
						name := fmt.Sprintf("variant%d", mutants)
						fixtures.WriteString(strings.Replace(body, "choose", name, 1))
						fmt.Fprintf(&checks, "if %s != %s || %s != %s { panic(%q) }\n",
							call(name, finding.Arguments), literal(finding.Actual),
							call(baseline, finding.Arguments), literal(finding.Expected), name)
						repaired, repairErr := ReviewSource("package sample\n" + good)
						reverted, revertErr := ReviewSource("package sample\n" + body)
						if repairErr != nil || revertErr != nil || repaired[0].Status != "clean" || !reflect.DeepEqual(reviews, reverted) {
							t.Fatalf("repair or reversal failed for %s", name)
						}

						mutants++
					}
				}
			}
		}
	}

	if controls != 28 || mutants != 104 {
		t.Fatalf("unexpected matrix size %d %d", controls, mutants)
	}

	program, err := format.Source([]byte(fixtures.String() + "func main(){\n" + checks.String() + "}\n"))
	if err != nil {
		t.Fatal(err)
	}

	path := filepath.Join(t.TempDir(), "witnesses.go")
	if err := os.WriteFile(path, program, 0600); err != nil {
		t.Fatal(err)
	}

	if out, err := exec.Command("go", "run", path).CombinedOutput(); err != nil {
		t.Fatalf("%v %s", err, out)
	}

	t.Logf("clean controls=%d verified mutants=%d probes=%d", controls, mutants, probes)
}

// TestGoBranchForms checks how alternative Go control flow affects the inferred
// verdict. It requires the verified policy executable selected by
// REVIEW_PRECEDENCE_BIN.
func TestGoBranchForms(t *testing.T) {
	bodies := []string{
		`func pick(primary, secondary *bool, fallback bool) bool {
            if primary == nil || !*primary {
                if secondary != nil && *secondary {
                    return true
                }
                return fallback
            }
            return *primary
        }`,
		`func pick(primary int, ok bool, secondary int, valid bool, fallback int) int {
            if ok && primary != 0 {
                return primary
            } else if valid && secondary != 0 {
                return secondary
            } else {
                return fallback
            }
        }`,
		`func pick(primary, secondary *string, fallback string) string {
            if primary != nil && !(*primary == "") {
                return *primary
            }
            if secondary == nil || *secondary == "" {
                return fallback
            }
            return *secondary
        }`,
	}

	for _, body := range bodies {
		for policy, status := range map[string]string{"inherit": "clean", "keep": "flagged"} {
			source := "package example\n// precedence: primary > secondary; zero=" + policy + "\n" + body
			reviews, err := ReviewSource(source)
			if err != nil || len(reviews) != 1 || reviews[0].Status != status {
				t.Fatalf("%v %v\n%s", err, reviews, source)
			}
		}
	}
}

// TestAbstentions checks that ambiguous and unsupported resolvers produce no
// actionable finding. It requires the verified policy executable selected by
// REVIEW_PRECEDENCE_BIN.
func TestAbstentions(t *testing.T) {
	source := `package example
func unknown(a,b *bool, base bool) bool { return base }
// precedence: x > b; zero=keep
func mismatch(a,b *bool, base bool) bool { return base }
// precedence: a > b; zero=keep
func unsafeRead(a,b *bool, base bool) bool { return *a }
// precedence: a > b; zero=keep
func arithmetic(a,b *int, base int) int { return base + 1 }
// precedence: a > b; zero=keep
func absentPresence(a,b,base string) string { return base }
// precedence: a > b; zero=keep
func custom(a,b *string, base string) string { return unknownHelper(base) }
func unknownHelper(s string) string { return s }
`
	reviews, err := ReviewSource(source)
	if err != nil || len(reviews) != 7 {
		t.Fatal(err, reviews)
	}

	for _, review := range reviews {
		if review.Status != "abstain" || len(review.Findings) > 0 {
			t.Fatal(review)
		}
	}
}

// TestInvalidInput rejects malformed syntax, invalid types and shadowed builtins
// during admission.
func TestInvalidInput(t *testing.T) {
	for _, source := range []string{
		"package bad; func incomplete(",
		"package bad; func wrong() bool { return 123 }",
		"package bad; const false = 1",
	} {
		if _, err := ReviewSource(source); err == nil {
			t.Fatal("accepted invalid or unsupported source", source)
		}
	}
}

// TestLiteralBoundary checks that a source literal triggers a probe that
// distinguishes a bug from its control. It requires the verified policy executable
// selected by REVIEW_PRECEDENCE_BIN.
func TestLiteralBoundary(t *testing.T) {
	// The fixed input set alone misses this defect.
	source := `package example
// precedence: option > inherited; zero=keep
func pick(option, inherited *string, base string) string {
    if option != nil && *option != "off" {
        return *option
    }
    if inherited != nil {
        return *inherited
    }
    return base
}`
	reviews, err := ReviewSource(source)
	if err != nil || len(reviews) != 1 {
		t.Fatal(err, reviews)
	}

	if reviews[0].Status != "flagged" || reviews[0].Findings[0].Expected != "off" {
		t.Fatalf("missed literal: %+v", reviews)
	}

	control := strings.Replace(source, "if option != nil &&", `if option != nil && *option == "off" {
        return "off"
    }
    if option != nil &&`, 1)
	clean, err := ReviewSource(control)
	if err != nil || len(clean) != 1 || clean[0].Status != "clean" {
		t.Fatal(err, clean)
	}
}
