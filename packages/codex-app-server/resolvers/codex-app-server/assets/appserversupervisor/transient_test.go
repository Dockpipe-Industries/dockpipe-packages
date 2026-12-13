package appserversupervisor

import "testing"

func TestPlanProjectionRejectsStepLineBreaks(t *testing.T) {
	for _, lineBreak := range []string{"\n", "\r", "\u2028", "\u2029"} {
		plan := []planStep{
			{Step: "Test" + lineBreak + "Explanation", Status: "pending"},
		}
		if text := projectPlan("", plan); text != "" {
			t.Fatalf("projected a multiline step with separator %q: %q", lineBreak, text)
		}
	}
}
