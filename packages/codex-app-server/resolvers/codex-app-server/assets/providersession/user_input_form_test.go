package providersession

import (
	"fmt"
	"strings"
	"testing"
)

func userInputFormFixture() (UserInputPrompt, UserInputResponse) {
	correlation := decisionCorrelation()
	prompt := UserInputPrompt{
		Correlation:   correlation,
		PromptRef:     "form-question-1",
		Kind:          UserInputPromptSelectOne,
		Header:        "First",
		Summary:       "Choose an option",
		MaxSelections: 1,
		Options:       []UserInputOption{{OptionRef: "first-option", Label: "Option", Description: "Option detail"}},
		Additional: []UserInputPrompt{
			{
				Correlation: correlation, PromptRef: "form-question-2",
				Kind: UserInputPromptText, Header: "Second", Summary: "Provide context", MaxTextBytes: 20,
			},
			{
				Correlation: correlation, PromptRef: "form-question-3",
				Kind: UserInputPromptSelectOne, Header: "Third", Summary: "Choose another option", MaxSelections: 1,
				Options: []UserInputOption{{OptionRef: "third-option", Label: "Option"}},
			},
		},
	}
	response := UserInputResponse{
		Correlation: correlation, PromptRef: prompt.PromptRef, SelectedOptionRefs: []string{"first-option"},
		Additional: []UserInputResponse{
			{Correlation: correlation, PromptRef: "form-question-2", Text: "Example context"},
			{Correlation: correlation, PromptRef: "form-question-3", SelectedOptionRefs: []string{"third-option"}},
		},
	}
	return prompt, response
}

func TestUserInputFormRequiresExactPositionalAnswers(t *testing.T) {
	prompt, response := userInputFormFixture()
	if err := response.ValidateFor(prompt); err != nil {
		t.Fatalf("valid form response was rejected: %v", err)
	}
	for _, test := range []struct {
		name   string
		mutate func(*UserInputResponse)
	}{
		{
			name: "missing answer",
			mutate: func(response *UserInputResponse) {
				response.Additional = response.Additional[:1]
			},
		},
		{
			name: "extra answer",
			mutate: func(response *UserInputResponse) {
				response.Additional = append(response.Additional, response.Additional[0])
			},
		},
		{
			name: "reordered answers",
			mutate: func(response *UserInputResponse) {
				response.Additional[0], response.Additional[1] = response.Additional[1], response.Additional[0]
			},
		},
		{
			name: "foreign correlation",
			mutate: func(response *UserInputResponse) {
				response.Additional[0].Correlation.DecisionID = "foreign"
			},
		},
		{
			name: "duplicate reference",
			mutate: func(response *UserInputResponse) {
				response.Additional[0].PromptRef = response.PromptRef
			},
		},
		{
			name: "nested answer",
			mutate: func(response *UserInputResponse) {
				response.Additional[0].Additional = []UserInputResponse{response.Additional[1]}
			},
		},
		{
			name: "foreign choice",
			mutate: func(response *UserInputResponse) {
				response.Additional[1].SelectedOptionRefs = []string{"first-option"}
			},
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			prompt, response := userInputFormFixture()
			test.mutate(&response)
			if err := response.ValidateFor(prompt); err == nil {
				t.Fatal("accepted an invalid form response")
			}
		})
	}
}

func TestUserInputFormValidatesEveryPromptAndBoundsTheBatch(t *testing.T) {
	for _, test := range []struct {
		name   string
		mutate func(*UserInputPrompt)
	}{
		{
			name: "duplicate reference",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[0].PromptRef = prompt.PromptRef
			},
		},
		{
			name: "unbound reference",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[0].PromptRef = "native reference"
			},
		},
		{
			name: "foreign correlation",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[0].Correlation.DecisionID = "foreign"
			},
		},
		{
			name: "nested question",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[0].Additional = []UserInputPrompt{prompt.Additional[1]}
			},
		},
		{
			name: "header bound",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[0].Header = strings.Repeat("é", 65)
			},
		},
		{
			name: "description bound",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[1].Options[0].Description = strings.Repeat("é", 257)
			},
		},
		{
			name: "directional formatting",
			mutate: func(prompt *UserInputPrompt) {
				prompt.Additional[1].Options[0].Description = "unsafe\u202e"
			},
		},
	} {
		t.Run(test.name, func(t *testing.T) {
			prompt, _ := userInputFormFixture()
			test.mutate(&prompt)
			request := UserInputRequest{Correlation: prompt.Correlation, PromptRef: prompt.PromptRef}
			if err := prompt.ValidateFor(request); err == nil {
				t.Fatal("accepted an invalid additional question")
			}
		})
	}

	prompt, _ := userInputFormFixture()
	question := prompt.Additional[0]
	prompt.Additional = nil
	for index := 1; index < MaxUserInputQuestions; index++ {
		question.PromptRef = fmt.Sprintf("question-extra-%d", index)
		prompt.Additional = append(prompt.Additional, question)
	}
	request := UserInputRequest{Correlation: prompt.Correlation, PromptRef: prompt.PromptRef}
	if err := prompt.ValidateFor(request); err != nil {
		t.Fatalf("rejected a form at the question limit: %v", err)
	}
	question.PromptRef = "over-limit"
	prompt.Additional = append(prompt.Additional, question)
	if err := prompt.ValidateFor(request); err == nil {
		t.Fatal("accepted a form beyond the question limit")
	}
}
