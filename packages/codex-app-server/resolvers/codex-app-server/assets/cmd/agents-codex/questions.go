package main

import (
	"context"
	"time"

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
	id, err := randomRef()
	if err != nil {
		return nil, err
	}
	return &question{id: id, prompt: prompt}, nil
}

func (q *question) show(output *outputStream) {
	options := make([]questionOption, 0, len(q.prompt.Options))
	for _, option := range q.prompt.Options {
		options = append(options, questionOption{ID: option.OptionRef, Label: option.Label})
	}
	output.write(outputMessage{Type: "question", ID: q.id, Text: q.prompt.Summary, Options: &options})
}

func (q *question) response(message inputMessage) (providersession.UserInputResponse, bool) {
	if q == nil || q.answered || message.ID != q.id || message.Allow != nil || (message.Choice == nil) == (message.Text == nil) {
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
