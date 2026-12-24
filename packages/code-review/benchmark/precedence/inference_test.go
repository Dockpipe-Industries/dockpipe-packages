package precedence

import (
	"strings"
	"testing"
)

func expect(t *testing.T, source, tests, status string) Review {
	t.Helper()
	if strings.Contains(source, "precedence:") {
		t.Fatal("annotation leaked into inference test")
	}
	reviews, err := ReviewWithTests(source, tests)
	if err != nil || len(reviews) != 1 || reviews[0].Status != status {
		t.Fatalf("want %s, got %+v %v\n%s\n%s", status, reviews, err, source, tests)
	}
	if status == "abstain" && (reviews[0].Probes != 0 || len(reviews[0].Findings) != 0) {
		t.Fatal("abstention retained partial results")
	}
	t.Logf("inference status=%s evidence=%s", reviews[0].Status, reviews[0].Evidence)
	return reviews[0]
}

func TestPlainGoDocs(t *testing.T) {
	controls, defects := 0, 0
	for _, kind := range []string{"bool", "int", "string"} {
		for _, pointer := range []bool{true, false} {
			for _, inherit := range []bool{true, false} {
				for _, reverse := range []bool{true, false} {
					order := "choose prefers cli over file and falls back to base."
					if reverse {
						order = "choose uses file first, then cli, then base."
					}
					zero := "Explicit zero values are preserved."
					if inherit {
						zero = "Zero values are ignored."
					}
					for _, mutation := range []string{"", "order", "zero", "fallback", "skip", "presence"} {
						if pointer && mutation == "presence" {
							continue
						}
						_, body, _ := strings.Cut(resolver(kind, pointer, inherit, reverse, mutation), "\n")
						body = strings.NewReplacer("supplied", "cliSet", "loaded", "filePresent").Replace(body)
						source := "package config\n// " + order + "\n// " + zero + "\n" + body
						status := "flagged"
						if mutation == "" || mutation == "order" && inherit && kind == "bool" {
							controls++
							status = "clean"
						} else {
							defects++
						}
						expect(t, source, "", status)
					}
				}
			}
		}
	}
	t.Logf("unannotated documentation: %d correct, %d faulty", controls, defects)
}

const implementation = `func Pick(local, remote *string, base string) string {
    if local != nil {
        return *local
    }
    if remote != nil {
        return *remote
    }
    return base
}`
const orderDoc = "// Pick prefers local over remote and falls back to base.\n"
const fullDoc = orderDoc + "// Explicit zero values are preserved.\n"
const packageLine = "package config\n"
const testOpening = `package config
import "testing"
func TestPick(t *testing.T) {
    first := "red"
    second := "gold"
    blank := ""
`
const fallbackChecks = `
    if Pick(nil, nil, "base") != "base" { t.Fatal("fallback") }
    if Pick(&first, nil, "base") != "red" { t.Fatal("first") }
    if Pick(nil, &second, "base") != "gold" { t.Fatal("second") }
`
const collision = `
    if Pick(&first, &second, "base") != "red" { t.Error("order") }
`
const zeros = `
    if Pick(&blank, nil, "base") != "" { t.Fatal("first empty") }
    if Pick(nil, &blank, "base") != "" { t.Fatal("second empty") }
`
const suiteText = testOpening + fallbackChecks + collision + zeros + "}"

func TestInferFromExamples(t *testing.T) {
	broken := strings.Replace(implementation, "local != nil", `local != nil && *local != ""`, 1)
	for _, doc := range []string{"", orderDoc, fullDoc} {
		expect(t, packageLine+doc+implementation, suiteText, "clean")
		finding := expect(t, packageLine+doc+broken, suiteText, "flagged")
		if finding.Findings[0].Expected != "" {
			t.Fatal(finding)
		}
	}
	exception := strings.Replace(implementation, "local != nil", `local != nil && *local != "default"`, 1)
	if review := expect(t, packageLine+exception, suiteText, "clean"); review.Probes != 6 {
		t.Fatal(review)
	}
	expect(t, packageLine+fullDoc+exception, suiteText, "flagged")
}

func TestAmbiguity(t *testing.T) {
	for _, doc := range []string{"", orderDoc, "// Pick never prefers local over remote.\n",
		fullDoc + "// Unless the file is empty.\n", strings.Replace(fullDoc, "remote", "other", 1)} {
		expect(t, packageLine+doc+implementation, "", "abstain")
	}
	for _, tests := range []string{
		testOpening + fallbackChecks + zeros + "}",
		testOpening + fallbackChecks + collision + strings.Split(zeros, "    if Pick(nil")[0] + "}",
		testOpening + collision + zeros + "}",
		strings.Replace(suiteText, `!= ""`, `!= "base"`, 1),
		strings.Replace(suiteText, `!= "red"`, `!= "blue"`, 1),
		strings.Replace(suiteText, "t.Fatal", "t.Log", 1),
		strings.Replace(suiteText, "TestPick", "testPick", 1),
	} {
		expect(t, packageLine+implementation, tests, "abstain")
	}
	contrary := strings.Replace(suiteText, collision, strings.Replace(collision, `!= "red"`, `!= "gold"`, 1), 1)
	expect(t, packageLine+fullDoc+implementation, contrary, "abstain")
	expect(t, packageLine+implementation, contrary, "flagged")
}

func TestSeparatePresence(t *testing.T) {
	source := packageLine + `func Limit(site int, siteOK bool, user int, userSet bool, defaultLimit int) int {
        if userSet && user != 0 {
            return user
        }
        if siteOK && site != 0 {
            return site
        }
        return defaultLimit
    }`
	tests := `package config
import "testing"
func TestLimits(t *testing.T) {
    if got := Limit(3,false,5,false,7); got != 7 { t.Errorf("got %d",got) }
    if got := Limit(3,true,5,false,7); got != 3 { t.Errorf("got %d",got) }
    if got := Limit(3,false,5,true,7); got != 5 { t.Errorf("got %d",got) }
    if got := Limit(3,true,5,true,7); got != 5 { t.Errorf("got %d",got) }
    if got := Limit(3,true,0,true,7); got != 3 { t.Errorf("got %d",got) }
    if got := Limit(0,true,5,false,7); got != 7 { t.Errorf("got %d",got) }
}`
	review := expect(t, source, tests, "clean")
	if !strings.Contains(review.Evidence, "user before site") || !strings.Contains(review.Evidence, "ignore zero=true") {
		t.Fatal(review)
	}
	expect(t, strings.Replace(source, "userSet && user != 0", "userSet", 1), tests, "flagged")
	expect(t, strings.ReplaceAll(source, "siteOK", "valid"), tests, "abstain")
	expect(t, source, strings.Replace(tests, "got != 3", "got != got", 1), "abstain")
}

func TestNonNilContract(t *testing.T) {
	doc := "// Enabled returns the first non-nil value from flag and setting, or base if both are nil.\n"
	body := `func Enabled(setting, flag *bool, base bool) bool {
        if flag != nil {
            return *flag
        }
        if setting == nil {
            return base
        }
        return *setting
    }`
	expect(t, packageLine+doc+body, "", "clean")
	expect(t, packageLine+doc+strings.Replace(body, "flag != nil", "flag != nil && *flag", 1), "", "flagged")
	expect(t, packageLine+body, "", "abstain")
}
