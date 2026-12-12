package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"strings"
	"sync"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const (
	maxInputBytes = 256 * 1024
	maxFrameBytes = 2 * 1024 * 1024
)

var identifier = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)

type inputMessage struct {
	Version   int    `json:"v"`
	Operation string `json:"op"`
	Prompt    string `json:"prompt"`
	Model     string `json:"model"`
	Reasoning string `json:"reasoning"`
	Thread    string `json:"thread"`
	ReadOnly  bool   `json:"read_only"`
	StateDir  string `json:"state_dir"`
	ID        string `json:"id"`
	Text      string `json:"text"`
	Allow     *bool  `json:"allow"`
}

func decodeMessage(line []byte) (inputMessage, error) {
	var message inputMessage
	if len(line) == 0 || !utf8.Valid(line) {
		return message, errors.New("invalid input frame")
	}
	decoder := json.NewDecoder(bytes.NewReader(line))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&message); err != nil {
		return message, errors.New("invalid input frame")
	}
	if err := decoder.Decode(new(json.RawMessage)); !errors.Is(err, io.EOF) {
		return message, errors.New("invalid input frame")
	}
	return message, nil
}

func validText(value string) bool {
	return strings.TrimSpace(value) != "" && len(value) <= maxInputBytes && !strings.ContainsRune(value, '\x00')
}

func newScanner(reader io.Reader) *bufio.Scanner {
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 4096), maxFrameBytes)
	return scanner
}

type outputMessage struct {
	Type   string  `json:"type"`
	Thread string  `json:"thread,omitempty"`
	Text   string  `json:"text,omitempty"`
	ID     string  `json:"id,omitempty"`
	Input  *uint64 `json:"input,omitempty"`
	Output *uint64 `json:"output,omitempty"`
	Status string  `json:"status,omitempty"`
}

type outputStream struct {
	mutex    sync.Mutex
	encoder  *json.Encoder
	streamed bool
	failed   bool
}

func (s *outputStream) write(message outputMessage) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	if !s.failed {
		s.failed = s.encoder.Encode(message) != nil
	}
	if message.Type == "delta" {
		s.streamed = true
	}
}

func (s *outputStream) activity(activity appserversupervisor.TransientActivity) {
	switch {
	case activity.Delta != "":
		s.write(outputMessage{Type: "delta", Text: activity.Delta})
	case activity.Tool != "":
		s.write(outputMessage{Type: "tool", Text: activity.Tool})
	case activity.InputTokens != nil && activity.OutputTokens != nil:
		s.write(outputMessage{Type: "usage", Input: activity.InputTokens, Output: activity.OutputTokens})
	}
}

func (s *outputStream) completeText(text string) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	if !s.streamed && !s.failed && text != "" {
		s.failed = s.encoder.Encode(outputMessage{Type: "delta", Text: text}) != nil
	}
}

func terminal(status, text string) outputMessage {
	return outputMessage{Type: "done", Status: status, Text: text}
}
