package main

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/providersession"
)

const answerDeliveryDeadline = 4 * time.Second

type questionOption struct {
	ID          string `json:"id"`
	Label       string `json:"label"`
	Description string `json:"description"`
}

type question struct {
	id       string
	prompt   providersession.UserInputPrompt
	answered bool
}

func (a *adapter) loadQuestion(ctx context.Context, request providersession.UserInputRequest) (*question, error) {
	prompt, err := a.supervisor.UserInputPrompt(ctx, request)
	if err != nil {
		return nil, err
	}
	if requiresForm(prompt) && !a.questionForms {
		return nil, errors.New("question forms were not negotiated")
	}
	id, err := randomRef()
	if err != nil {
		return nil, err
	}
	return &question{id: id, prompt: prompt}, nil
}

func (q *question) show(output *outputStream) {
	if requiresForm(q.prompt) {
		fields := []questionField{projectField(q.prompt)}
		for _, prompt := range q.prompt.Additional {
			fields = append(fields, projectField(prompt))
		}
		output.write(outputMessage{Type: "question", ID: q.id, Fields: fields})
		return
	}
	options := make([]questionOption, 0, len(q.prompt.Options))
	for _, option := range q.prompt.Options {
		options = append(options, questionOption{ID: option.OptionRef, Label: option.Label})
	}
	distinguishChoices(options)
	output.write(outputMessage{Type: "question", ID: q.id, Text: q.prompt.Summary, Options: &options})
}

func (q *question) response(message inputMessage) (providersession.UserInputResponse, bool) {
	if q == nil || q.answered || message.ID != q.id || message.Allow != nil {
		return providersession.UserInputResponse{}, false
	}
	if requiresForm(q.prompt) {
		return q.formResponse(message)
	}
	if message.Answers != nil || (message.Choice == nil) == (message.Text == nil) {
		return providersession.UserInputResponse{}, false
	}
	response := providersession.UserInputResponse{Correlation: q.prompt.Correlation, PromptRef: q.prompt.PromptRef}
	if message.Choice != nil {
		response.SelectedOptionRefs = []string{*message.Choice}
	} else {
		response.Text = *message.Text
	}
	return response, response.ValidateFor(q.prompt) == nil
}

func (a *adapter) answer(ctx context.Context, response providersession.UserInputResponse) <-chan error {
	return dispatch(func() error {
		ctx, cancel := context.WithTimeout(ctx, answerDeliveryDeadline)
		defer cancel()
		return a.supervisor.RespondUserInput(ctx, response)
	})
}

// Native answers use opaque option references. The UI additionally requires
// distinct labels, even when the original choices differ only by case.
func distinguishChoices(options []questionOption) {
	// Normalize the entire display set before checking for collisions. The
	// supervisor retains the original provider answer behind each option ID.
	for index := range options {
		words := strings.FieldsFunc(options[index].Label, func(character rune) bool {
			return !unicode.IsPrint(character) || unicode.IsSpace(character)
		})
		label := strings.Join(words, " ")
		if label == "" {
			label = fmt.Sprintf("Option %d", index+1)
		}
		options[index].Label = label
	}

	for index := range options {
		label := strings.TrimSpace(options[index].Label)
		if !containsLabel(options[:index], label) {
			continue
		}
		// Reserve all original names, including later choices. With at most
		// sixteen options a free numbered prefix always exists.
		for number := index + 1; ; number++ {
			prefix := fmt.Sprintf("[%d] ", number)
			for len(prefix)+len(label) > 128 {
				_, size := utf8.DecodeLastRuneInString(label)
				label = label[:len(label)-size]
			}
			candidate := prefix + strings.TrimSpace(label)
			if !containsLabel(options, candidate) {
				options[index].Label = candidate
				break
			}
		}
	}
}

func containsLabel(options []questionOption, label string) bool {
	for _, option := range options {
		if strings.EqualFold(strings.TrimSpace(option.Label), label) {
			return true
		}
	}
	return false
}
