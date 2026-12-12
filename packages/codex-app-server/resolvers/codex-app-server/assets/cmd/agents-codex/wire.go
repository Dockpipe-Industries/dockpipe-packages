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
	"sync/atomic"
	"time"
	"unicode/utf8"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

const (
	maxInputBytes = 256 * 1024
	maxFrameBytes = 2 * 1024 * 1024
)

var identifier = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)

type inputMessage struct {
	Version   int     `json:"v"`
	Operation string  `json:"op"`
	Section   string  `json:"section"`
	Prompt    string  `json:"prompt"`
	Model     string  `json:"model"`
	Reasoning string  `json:"reasoning"`
	Thread    string  `json:"thread"`
	ReadOnly  bool    `json:"read_only"`
	StateDir  string  `json:"state_dir"`
	ID        string  `json:"id"`
	Text      *string `json:"text,omitempty"`
	Choice    *string `json:"choice,omitempty"`
	Allow     *bool   `json:"allow"`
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
	Type                string            `json:"type"`
	Thread              string            `json:"thread,omitempty"`
	Text                string            `json:"text,omitempty"`
	ID                  string            `json:"id,omitempty"`
	Input               *uint64           `json:"input,omitempty"`
	Output              *uint64           `json:"output,omitempty"`
	Status              string            `json:"status,omitempty"`
	Efforts             []string          `json:"efforts,omitempty"`
	Options             *[]questionOption `json:"options,omitempty"`
	unconfirmedShutdown bool
}

const (
	maxOutputQueue      = 64
	outputWriteDeadline = 2 * time.Second
)

type outputStream struct {
	mutex    sync.Mutex
	queue    chan outputMessage
	drained  chan struct{}
	stalled  chan struct{}
	stop     func()
	streamed bool
	closed   bool
	failed   atomic.Bool
}

func newOutputStream(writer io.Writer, stop func()) *outputStream {
	stream := &outputStream{
		queue: make(chan outputMessage, maxOutputQueue), drained: make(chan struct{}),
		stalled: make(chan struct{}), stop: stop,
	}
	go stream.encode(writer)
	return stream
}

func (s *outputStream) encode(writer io.Writer) {
	defer close(s.drained)
	encoder := json.NewEncoder(writer)
	for message := range s.queue {
		timer := time.AfterFunc(outputWriteDeadline, s.fail)
		err := encoder.Encode(message)
		if !timer.Stop() || err != nil {
			s.fail()
			return
		}
	}
}

func (s *outputStream) fail() {
	if s.failed.CompareAndSwap(false, true) {
		close(s.stalled)
		if s.stop != nil {
			s.stop()
		}
	}
}

// close flushes the bounded queue while each write meets its deadline. The
// encoder signals a stall independently so a blocked writer cannot hold exit.
func (s *outputStream) close() bool {
	s.mutex.Lock()
	if !s.closed {
		s.closed = true
		close(s.queue)
	}
	s.mutex.Unlock()
	select {
	case <-s.drained:
		return !s.failed.Load()
	case <-s.stalled:
		return false
	}
}

func (s *outputStream) write(message outputMessage) {
	s.mutex.Lock()
	defer s.mutex.Unlock()
	s.enqueueLocked(message)
}

func (s *outputStream) enqueueLocked(message outputMessage) {
	if s.closed || s.failed.Load() {
		return
	}
	select {
	case s.queue <- message:
		if message.Type == "delta" {
			s.streamed = true
		}
	case <-s.stalled:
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
	if !s.streamed && text != "" {
		s.enqueueLocked(outputMessage{Type: "delta", Text: text})
	}
}

func terminal(status, text string) outputMessage {
	return outputMessage{Type: "done", Status: status, Text: text}
}
