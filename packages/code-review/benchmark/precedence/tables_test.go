package precedence

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const pointerTests = `package config
import "testing"
func TestPick(t *testing.T) {
    red := "red"
    gold := "gold"
    empty := ""
    cases := []struct {
        name string
        local, remote *string
        base, want string
    }{
        {name:"absent", base:"base", want:"base"},
        {name:"local", local:&red, base:"base", want:"red"},
        {name:"remote", remote:&gold, base:"base", want:"gold"},
        {name:"both", local:&red, remote:&gold, base:"base", want:"red"},
        {name:"clear", local:&empty, base:"base", want:""},
        {name:"reset", remote:&empty, base:"base", want:""},
    }
    for _, tc := range cases {
        t.Run(tc.name, func(t *testing.T) {
            if got := Pick(tc.local, tc.remote, tc.base); got != tc.want {
                t.Errorf("got %q want %q", got, tc.want)
            }
        })
    }
}`

const numbers = `package config
func Limit(site int, siteSet bool, user int, userSet bool, base int) int {
    if userSet && user != 0 {
        return user
    }
    if siteSet && site != 0 {
        return site
    }
    return base
}`

const numberTests = `package config
import "testing"
func TestLimit(t *testing.T) {
    for _, row := range []struct {
        site int
        hasSite bool
        user int
        hasUser bool
        base, want int
    }{
        {4,false,5,false,9,9},
        {4,true,5,false,9,4},
        {4,false,5,true,9,5},
        {4,true,5,true,9,5},
        {4,true,0,true,9,4},
        {0,true,5,false,9,9},
    } {
        if Limit(row.site,row.hasSite,row.user,row.hasUser,row.base) != row.want {
            t.Fatal("wrong limit")
        }
    }
}`

// Only compiled, local fixtures authored here are passed to this helper.
func runFixture(t *testing.T, source, tests string, shouldFail bool) {
	t.Helper()
	dir := t.TempDir()
	for name, data := range map[string]string{"resolver.go": source, "resolver_test.go": tests} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	cmd := exec.Command("go", "test", "-count=1", "resolver.go", "resolver_test.go")
	cmd.Dir = dir
	output, err := cmd.CombinedOutput()
	if shouldFail {
		if err == nil || !strings.Contains(string(output), "--- FAIL: Test") {
			t.Fatalf("expected assertion failure: %v %s", err, output)
		}
	} else if err != nil {
		t.Fatalf("%v %s", err, output)
	}
}

func TestTables(t *testing.T) {
	broken := strings.Replace(implementation, "local != nil", `local != nil && *local != ""`, 1)
	variants := []struct{ source, broken, tests string }{
		{packageLine + implementation, packageLine + broken, pointerTests},
		{numbers, strings.Replace(numbers, "userSet && user != 0", "userSet", 1), numberTests},
		{numbers, strings.Replace(numbers, "if userSet", "if user != 0 || userSet", 1), numberTests},
		{numbers, strings.Replace(numbers, "return base", "return 0", 1), numberTests},
	}
	for _, fixture := range variants {
		for _, defective := range []bool{false, true} {
			source, status := fixture.source, "clean"
			if defective {
				source, status = fixture.broken, "flagged"
			}
			review := expect(t, source, fixture.tests, status)
			if review.Probes != 6 {
				t.Fatal(review)
			}
			runFixture(t, source, fixture.tests, defective)
		}
	}
}

func TestTableUncertainty(t *testing.T) {
	for _, change := range [][2]string{
		{"t.Errorf", "t.Logf"},
		{"t.Run(tc.name", "if tc.name == \"clear\" { continue }; t.Run(tc.name"},
		{"if got :=", "t.Parallel(); if got :="},
		{"if got :=", "tc.local = nil; if got :="},
		{"for _, tc", "cases = cases[:2]; for _, tc"},
		{`remote:&gold, base:"base", want:"red"`, `remote:&gold, base:"base", want:"wrong"`},
		{`remote:&empty, base:"base", want:""`, `remote:&empty, base:"base", want:"base"`},
		{`{name:"clear", local:&empty, base:"base", want:""},`, ""},
		{`{name:"both", local:&red, remote:&gold, base:"base", want:"red"},`, ""},
		{"remote:&gold, base:\"base\", want:\"red\"", "remote:&red, base:\"base\", want:\"red\""},
	} {
		tests := strings.Replace(pointerTests, change[0], change[1], 1)
		if tests == pointerTests {
			t.Fatal("missing mutation", change)
		}
		expect(t, packageLine+implementation, tests, "abstain")
	}
	opposite := "// Pick uses base as the fallback. remote overrides local. Empty strings count as set.\n"
	expect(t, packageLine+opposite+implementation, pointerTests, "abstain")
}

func TestBroaderDocs(t *testing.T) {
	keep := []string{
		"Pick returns local if non-nil, otherwise remote if non-nil, otherwise base.",
		"Pick returns the first non-nil value in order: local, remote, then base.",
		"Pick checks `local` before `remote`, falling back to base. An empty string is a valid override.",
		"Pick resolves the value. local takes precedence over remote. If neither is set, it returns base. Zero values count as set.",
		"Pick uses base as the fallback. local overrides remote. Empty strings count as set.",
		"Pick resolves values in descending order of priority: local, remote, base. A zero value is a valid override.",
	}
	ignore := []string{
		"Pick uses local in preference to remote, with base as the default. Empty strings are skipped.",
		"Pick uses base as the fallback. local overrides remote. An empty string counts as unset.",
		"Pick checks local before remote, falling back to base. A zero value counts as unset.",
	}
	skipEmpty := strings.Replace(implementation, "local != nil", `local != nil && *local != ""`, 1)
	skipEmpty = strings.Replace(skipEmpty, "remote != nil", `remote != nil && *remote != ""`, 1)
	for _, doc := range keep {
		prefix := packageLine + "// " + doc + "\n"
		expect(t, prefix+implementation, "", "clean")
		expect(t, prefix+skipEmpty, "", "flagged")
	}
	for _, doc := range ignore {
		prefix := packageLine + "// " + doc + "\n"
		expect(t, prefix+skipEmpty, "", "clean")
		expect(t, prefix+implementation, "", "flagged")
	}
	for _, doc := range []string{
		keep[2] + " Except for inherited settings.",
		strings.Replace(keep[4], "overrides", "never overrides", 1),
		strings.Replace(keep[4], "local", "Local", 1),
		strings.Replace(keep[4], "Empty strings count as set", "False counts as unset", 1),
		keep[3] + " Empty strings are skipped.",
		"Pick uses base as the fallback. local overrides remote.",
		"Pick may prefer local over remote.",
	} {
		expect(t, packageLine+"// "+doc+"\n"+implementation, "", "abstain")
	}
}

func TestTableCombined(t *testing.T) {
	standalone := strings.Replace(pointerTests, "if got := Pick(tc.local, tc.remote, tc.base); got != tc.want", "got := Pick(tc.local, tc.remote, tc.base)\n            if got != tc.want", 1)
	order := "// Pick checks local before remote, falling back to base.\n"
	special := strings.Replace(implementation, "local != nil", `local != nil && *local != "inherit"`, 1)
	source := packageLine + order + special
	review := expect(t, source, standalone, "clean")
	if review.Probes != 6 {
		t.Fatal(review)
	}
	runFixture(t, source, standalone, false)
	// Distinguish a literal outside the original test evidence from an
	// explicit assertion that the same literal wins.
	withSpecial := strings.ReplaceAll(standalone, `"red"`, `"inherit"`)
	expect(t, source, withSpecial, "flagged")
	runFixture(t, source, withSpecial, true)
	expect(t, packageLine+order+implementation, standalone, "clean")
	expect(t, packageLine+order+"// Empty strings are skipped.\n"+implementation, standalone, "abstain")
}

func TestTableBool(t *testing.T) {
	source := `package config
func Active(local bool, localSet bool, env bool, envSet bool, base bool) bool {
    if localSet {
        return local
    }
    if envSet {
        return env
    }
    return base
}`
	tests := `package config
import "testing"
func TestActive(t *testing.T) {
    rows := []struct { local, localSet, env, envSet, base, want bool }{
        {base:true, want:true},
        {local:true,localSet:true,want:true},
        {env:true,envSet:true,want:true},
        {localSet:true,env:true,envSet:true,want:false},
        {envSet:true,base:true,want:false},
        {localSet:true,base:true,want:false},
    }
    for _,r:=range rows {
        got:=Active(r.local,r.localSet,r.env,r.envSet,r.base)
        if got!=r.want {
            t.Error("incorrect flag")
        }
    }
}`
	expect(t, source, tests, "clean")
	runFixture(t, source, tests, false)
	broken := strings.Replace(source, "if localSet", "if localSet && local", 1)
	expect(t, broken, tests, "flagged")
	runFixture(t, broken, tests, true)
	doc := "// Active uses base as the fallback. local overrides env. An explicit false counts as set.\n"
	expect(t, strings.Replace(source, "func Active", doc+"func Active", 1), tests, "clean")
	expect(t, strings.Replace(broken, "func Active", doc+"func Active", 1), tests, "flagged")
}
