package main

import (
	"encoding/json"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type inputMessage struct {
	OutputSchema   json.RawMessage `json:"output_schema,omitempty"`
	schema         string
	goalChange     *appserversupervisor.ThreadGoalChange
	skillSetting   *appserversupervisor.SkillSettingRequest
	SkillID        json.RawMessage `json:"skill_id,omitempty"`
	SkillIDs       json.RawMessage `json:"skill_ids,omitempty"`
	FileReference  json.RawMessage `json:"file_reference,omitempty"`
	FileReferences json.RawMessage `json:"file_references,omitempty"`
	Review         json.RawMessage `json:"review,omitempty"`
	Version        int             `json:"v"`
	Operation      string          `json:"op"`
	Section        string          `json:"section"`
	Prompt         string          `json:"prompt"`
	Image          json.RawMessage `json:"image,omitempty"`
	Images         json.RawMessage `json:"images,omitempty"`
	Model          string          `json:"model"`
	Reasoning      string          `json:"reasoning"`
	Thread         string          `json:"thread"`
	ForkPoint      json.RawMessage `json:"fork_point,omitempty"`
	ForkThread     json.RawMessage `json:"fork_thread,omitempty"`
	ForkAttempt    json.RawMessage `json:"fork_attempt,omitempty"`
	Search         json.RawMessage `json:"search,omitempty"`
	Cursor         json.RawMessage `json:"cursor,omitempty"`
	ReadOnly       bool            `json:"read_only"`
	QuestionForms  bool            `json:"question_forms,omitempty"`
	Answers        json.RawMessage `json:"answers,omitempty"`
	TerminalOutput bool            `json:"terminal_output,omitempty"`
	RateLimitAlert bool            `json:"rate_limit_alert,omitempty"`
	StateDir       string          `json:"state_dir"`
	ID             string          `json:"id"`
	Text           *string         `json:"text,omitempty"`
	Choice         *string         `json:"choice,omitempty"`
	Allow          *bool           `json:"allow"`
}
