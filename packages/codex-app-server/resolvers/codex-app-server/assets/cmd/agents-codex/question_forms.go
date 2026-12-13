package main

import (
	"bytes"
	"encoding/json"

	"dockpipe.packages/codex-app-server/providersession"
)

func requiresForm(prompt providersession.UserInputPrompt) bool {
	return prompt.AllowOther || len(prompt.Additional) > 0
}

type questionField struct {
	AllowOther bool             `json:"allow_other,omitempty"`
	ID         string           `json:"id"`
	Header     string           `json:"header"`
	Text       string           `json:"text"`
	Options    []questionOption `json:"options"`
}

func projectField(prompt providersession.UserInputPrompt) questionField {
	field := questionField{
		AllowOther: prompt.AllowOther,
		ID:         prompt.PromptRef,
		Header:     prompt.Header,
		Text:       prompt.Summary,
		Options:    make([]questionOption, 0, len(prompt.Options)),
	}
	for _, option := range prompt.Options {
		field.Options = append(field.Options, questionOption{
			ID:          option.OptionRef,
			Label:       option.Label,
			Description: option.Description,
		})
	}
	distinguishChoices(field.Options)
	return field
}

type fieldAnswer struct {
	ID     string  `json:"id"`
	Choice *string `json:"choice,omitempty"`
	Text   *string `json:"text,omitempty"`
}

// Each answer contains exactly two distinct string fields. Reject duplicate
// keys and nulls instead of letting the JSON decoder overwrite a selection.
func readFieldAnswer(decoder *json.Decoder) (fieldAnswer, bool) {
	var answer fieldAnswer
	token, err := decoder.Token()
	if err != nil || token != json.Delim('{') {
		return answer, false
	}
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return fieldAnswer{}, false
		}
		token, err := decoder.Token()
		value, ok := token.(string)
		if err != nil || !ok || value == "" {
			return fieldAnswer{}, false
		}
		switch {
		case key == "id" && answer.ID == "":
			answer.ID = value
		case key == "choice" && answer.Choice == nil:
			answer.Choice = &value
		case key == "text" && answer.Text == nil:
			answer.Text = &value
		default:
			return fieldAnswer{}, false
		}
	}
	token, err = decoder.Token()
	valid := err == nil && token == json.Delim('}') && answer.ID != "" && (answer.Text == nil) != (answer.Choice == nil)
	return answer, valid
}

// Keep the request and all field identities intact until the supervisor
// validates the complete ordered response. No partial answers are sent.
func (q *question) formResponse(message inputMessage) (providersession.UserInputResponse, bool) {
	var empty providersession.UserInputResponse
	if message.Choice != nil || message.Text != nil || len(message.Answers) == 0 {
		return empty, false
	}
	decoder := json.NewDecoder(bytes.NewReader(message.Answers))
	token, err := decoder.Token()
	if err != nil || token != json.Delim('[') {
		return empty, false
	}
	var response providersession.UserInputResponse
	for index := 0; index <= len(q.prompt.Additional); index++ {
		answer, ok := readFieldAnswer(decoder)
		if !ok {
			return empty, false
		}
		item := providersession.UserInputResponse{
			Correlation: q.prompt.Correlation,
			PromptRef:   answer.ID,
		}
		if answer.Choice != nil {
			item.SelectedOptionRefs = []string{*answer.Choice}
		} else {
			item.Text = *answer.Text
		}
		if index == 0 {
			response = item
		} else {
			response.Additional = append(response.Additional, item)
		}
	}
	token, err = decoder.Token()
	if err != nil || token != json.Delim(']') {
		return empty, false
	}
	return response, response.ValidateFor(q.prompt) == nil
}
