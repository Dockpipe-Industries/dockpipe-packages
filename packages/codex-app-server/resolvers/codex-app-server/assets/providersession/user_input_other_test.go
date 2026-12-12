package providersession

import (
	"strings"
	"testing"
)

func TestUserInputOtherAcceptsExactlyOneChoiceOrBoundedText(t *testing.T) {
	prompt, original := userInputFormFixture()
	prompt.AllowOther = true
	prompt.MaxTextBytes = maxUserInputTextBytes

	for _, test := range []struct {
		name       string
		selections []string
		text       string
		valid      bool
	}{
		{name: "choice", selections: []string{"first-option"}, valid: true},
		{name: "custom", text: strings.Repeat("é", maxUserInputTextBytes/2), valid: true},
		{name: "too long", text: strings.Repeat("é", maxUserInputTextBytes/2+1)},
		{name: "both", selections: []string{"first-option"}, text: "another answer"},
		{name: "blank", text: " \n "},
		{name: "NUL", text: "answer\x00"},
		{name: "missing"},
		{name: "unknown choice", selections: []string{"third-option"}},
	} {
		t.Run(test.name, func(t *testing.T) {
			response := original
			response.SelectedOptionRefs = test.selections
			response.Text = test.text
			if err := response.ValidateFor(prompt); (err == nil) != test.valid {
				t.Fatalf("custom choice response validation = %v, expected valid=%t", err, test.valid)
			}
		})
	}
}

func TestUserInputOtherRequiresASingleChoiceAndValidTextLimit(t *testing.T) {
	prompt, _ := userInputFormFixture()
	request := UserInputRequest{Correlation: prompt.Correlation, PromptRef: prompt.PromptRef}

	for _, test := range []struct {
		name       string
		kind       UserInputPromptKind
		allowOther bool
		maxText    int
	}{
		{name: "missing limit", kind: UserInputPromptSelectOne, allowOther: true},
		{name: "oversized limit", kind: UserInputPromptSelectOne, allowOther: true, maxText: maxUserInputTextBytes + 1},
		{name: "limit alone", kind: UserInputPromptSelectOne, maxText: maxUserInputTextBytes},
		{name: "multiple choices", kind: UserInputPromptSelectMany, allowOther: true, maxText: maxUserInputTextBytes},
		{name: "ordinary text", kind: UserInputPromptText, allowOther: true, maxText: maxUserInputTextBytes},
	} {
		t.Run(test.name, func(t *testing.T) {
			question := prompt
			question.Kind = test.kind
			question.AllowOther = test.allowOther
			question.MaxTextBytes = test.maxText
			if question.Kind == UserInputPromptText {
				question.Options = nil
				question.MaxSelections = 0
			}
			if err := question.ValidateFor(request); err == nil {
				t.Fatal("accepted invalid custom choice settings")
			}
		})
	}
}
