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
	maxInputBytes             = 256 * 1024
	maxFrameBytes             = 2 * 1024 * 1024
	maxMultiImageRequestBytes = 1024 * 1024
)

var identifier = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)

var skillIdentifier = regexp.MustCompile(`^skill-[0-9a-f]{64}$`)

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
	if message.OutputSchema != nil {
		fields, err := uniqueRequestFields(line)
		if err != nil || fields["output_schema"] == nil || message.Operation != "start" || !message.ReadOnly {
			return inputMessage{}, errRequestFields
		}
		for key := range fields {
			switch key {
			case "v", "op", "prompt", "read_only", "state_dir", "reasoning", "output_schema":
			default:
				return inputMessage{}, errRequestFields
			}
		}
		if json.Unmarshal(message.OutputSchema, &message.schema) != nil ||
			!appserversupervisor.ValidReviewSchema(message.schema) {
			return inputMessage{}, errRequestFields
		}
	}
	return message, nil
}

// A separate operation prevents old resolvers from sending the instructions
// without the reviewed images. Validate the original keys before dispatch.
func (message inputMessage) validImageSteer(line []byte) bool {
	if len(line) > maxMultiImageRequestBytes || message.Operation != "steer_images" ||
		message.Text == nil || len(*message.Text) > 4096 || !validText(*message.Text) {
		return false
	}
	fields, err := uniqueRequestFields(line)
	return err == nil && len(fields) == 3 && fields["op"] != nil && fields["text"] != nil && fields["images"] != nil
}

func (message inputMessage) invalidControlPayload() bool {
	if message.FileReference != nil || message.FileReferences != nil {
		return true
	}
	return message.ForkPoint != nil || message.ForkAttempt != nil || message.ForkThread != nil || message.hasSkills() || message.Review != nil || message.Image != nil || message.Images != nil || message.TerminalOutput || message.RateLimitAlert ||
		message.Search != nil || message.Cursor != nil || message.Thread != "" ||
		message.QuestionForms || (message.Answers != nil && message.Operation != "answer")
}

func (message inputMessage) hasSkills() bool {
	return message.SkillID != nil || message.SkillIDs != nil
}

// A selection belongs to one ordinary text turn. Reject duplicate keys,
// case-folded aliases and ambiguous combinations of single and list input.
func (message inputMessage) selectedSkills(line []byte) ([]string, error) {
	fields, err := uniqueRequestFields(line)
	if err != nil {
		return nil, err
	}
	for key := range fields {
		switch key {
		case "v", "op", "prompt", "read_only", "model", "reasoning", "state_dir", "thread", "question_forms", "skill_id", "skill_ids":
		default:
			return nil, errors.New("unexpected skill request field")
		}
	}
	if message.Operation != "start" || (message.SkillID != nil && message.SkillIDs != nil) {
		return nil, errors.New("invalid skill request")
	}
	var ids []string
	if message.SkillID != nil {
		var id string
		if json.Unmarshal(message.SkillID, &id) != nil {
			return nil, errors.New("invalid skill selection")
		}
		ids = []string{id}
	} else if json.Unmarshal(message.SkillIDs, &ids) != nil || len(ids) < 2 || len(ids) > appserversupervisor.MaxTurnSkills {
		return nil, errors.New("invalid skill list")
	}
	seen := make(map[string]bool, len(ids))
	for _, id := range ids {
		if seen[id] || !skillIdentifier.MatchString(id) {
			return nil, errors.New("invalid or repeated skill")
		}
		seen[id] = true
	}
	return ids, nil
}

func (message inputMessage) selectedFiles(line []byte) ([]string, error) {
	fields, err := uniqueRequestFields(line)
	if err != nil {
		return nil, err
	}
	for key := range fields {
		switch key {
		case "v", "op", "prompt", "read_only", "model", "reasoning", "state_dir", "thread", "question_forms",
			"rate_limit_alert", "file_reference", "file_references":
		default:
			return nil, errors.New("unexpected file reference field")
		}
	}
	if message.Operation != "start" || (message.FileReference == nil) == (message.FileReferences == nil) {
		return nil, errors.New("expected a single file reference or a list")
	}
	var paths []string
	if message.FileReference != nil {
		var path string
		if json.Unmarshal(message.FileReference, &path) != nil {
			return nil, errors.New("invalid file reference")
		}
		paths = []string{path}
	} else if json.Unmarshal(message.FileReferences, &paths) != nil || len(paths) < 2 {
		return nil, errors.New("invalid file reference list")
	}
	if !appserversupervisor.ValidFileReferences(message.Prompt, paths) {
		return nil, errors.New("invalid file references")
	}
	return paths, nil
}

func (message inputMessage) inlineImages() (appserversupervisor.InlineImages, error) {
	if message.Images != nil {
		var dataURLs []string
		if message.Image != nil || json.Unmarshal(message.Images, &dataURLs) != nil || len(dataURLs) < 2 {
			return appserversupervisor.InlineImages{}, appserversupervisor.ErrInvalidInlineImage
		}
		return appserversupervisor.ParseInlineImages(dataURLs)
	}
	if message.Image == nil {
		return appserversupervisor.InlineImages{}, nil
	}
	var dataURL string
	if err := json.Unmarshal(message.Image, &dataURL); err != nil {
		return appserversupervisor.InlineImages{}, appserversupervisor.ErrInvalidInlineImage
	}
	return appserversupervisor.ParseInlineImages([]string{dataURL})
}

func (message inputMessage) inspectionRequest() (appserversupervisor.InspectionRequest, string, error) {
	request := appserversupervisor.InspectionRequest{
		Section: appserversupervisor.InspectionSection(message.Section),
		Thread:  message.Thread,
	}
	if message.Search != nil {
		if !request.Section.SupportsSearch() {
			return request, "", errors.New("search is unavailable for this section")
		}
		var search *string
		if json.Unmarshal(message.Search, &search) != nil || search == nil {
			return request, "", errors.New("search must be a string")
		}
		request.Search = *search
	}
	var cursor string
	if message.Cursor != nil && (json.Unmarshal(message.Cursor, &cursor) != nil || cursor == "") {
		return request, "", appserversupervisor.ErrInspectionCursor
	}
	return request, cursor, request.Validate()
}

func validText(value string) bool {
	return strings.TrimSpace(value) != "" && len(value) <= maxInputBytes && !strings.ContainsRune(value, '\x00')
}

func newScanner(reader io.Reader) *bufio.Scanner {
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 4096), maxFrameBytes)
	scanner.Split(scanInputLine)
	return scanner
}

// scanInputLine retains the line ending for the encoded request byte budget.
func scanInputLine(data []byte, atEOF bool) (int, []byte, error) {
	if newline := bytes.IndexByte(data, '\n'); newline >= 0 {
		end := newline + 1
		return end, data[:end], nil
	}
	if atEOF && len(data) != 0 {
		return len(data), data, nil
	}
	return 0, nil, nil
}

type outputMessage struct {
	ApprovalKind        string            `json:"approval_kind,omitempty"`
	DenialEndsTurn      bool              `json:"denial_ends_turn,omitempty"`
	Type                string            `json:"type"`
	Thread              string            `json:"thread,omitempty"`
	Text                string            `json:"text,omitempty"`
	ID                  string            `json:"id,omitempty"`
	Input               *uint64           `json:"input,omitempty"`
	Output              *uint64           `json:"output,omitempty"`
	CachedInput         *uint64           `json:"cached_input,omitempty"`
	ReasoningOutput     *uint64           `json:"reasoning_output,omitempty"`
	RunTokens           *uint64           `json:"run_tokens,omitempty"`
	ContextWindow       *uint64           `json:"context_window,omitempty"`
	Status              string            `json:"status,omitempty"`
	Efforts             []string          `json:"efforts,omitempty"`
	NextCursor          string            `json:"next_cursor,omitempty"`
	Fields              []questionField   `json:"fields,omitempty"`
	Options             *[]questionOption `json:"options,omitempty"`
	unconfirmedShutdown bool
}

const (
	maxOutputQueue       = 64
	maxOutputLineBytes   = 256 * 1024
	maxDeltaContentBytes = maxOutputLineBytes - len(`{"type":"delta","text":""}`) - 1
	maxJSONEscapeBytes   = 6
	outputWriteDeadline  = 2 * time.Second
)

type outputStream struct {
	mutex         sync.Mutex
	queue         chan outputMessage
	drained       chan struct{}
	stalled       chan struct{}
	stop          func()
	streamed      bool
	terminalBytes int
	closed        bool
	failed        atomic.Bool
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
	for message := range s.queue {
		if !s.writeMessage(writer, message) {
			s.fail()
			return
		}
	}
}

func (s *outputStream) writeMessage(writer io.Writer, message outputMessage) bool {
	if message.Type != "delta" || len(message.Text) <= maxDeltaContentBytes/maxJSONEscapeBytes {
		return s.writeFrame(writer, message)
	}

	remaining := message.Text
	for remaining != "" {
		length := deltaPrefixLength(remaining)
		message.Text = remaining[:length]
		remaining = remaining[length:]
		if !s.writeFrame(writer, message) {
			return false
		}
	}
	return true
}

func (s *outputStream) writeFrame(writer io.Writer, message outputMessage) bool {
	var encoded bytes.Buffer
	encoder := json.NewEncoder(&encoded)
	// These are plain JSONL. Escaping HTML can expand inspection pages
	// beyond 1 MiB or a full question form beyond the 256 KiB line limit.
	encoder.SetEscapeHTML(message.Type != "option" && len(message.Fields) == 0)
	if err := encoder.Encode(message); err != nil || encoded.Len() > maxOutputLineBytes {
		return false
	}
	frame := encoded.Bytes()
	timer := time.AfterFunc(outputWriteDeadline, s.fail)
	written, err := writer.Write(frame)
	return timer.Stop() && err == nil && written == len(frame)
}

// deltaPrefixLength counts the default encoding/json escapes and stops at a
// UTF-8 boundary before the content would exceed the Agents JSONL budget.
func deltaPrefixLength(text string) int {
	var encodedBytes int
	for offset := 0; offset < len(text); {
		character, width := utf8.DecodeRuneInString(text[offset:])
		switch {
		case character == '"' || character == '\\' || strings.ContainsRune("\b\f\n\r\t", character):
			encodedBytes += 2
		case character < 0x20 || character == '&' || character == '<' || character == '>' ||
			character == '\u2028' || character == '\u2029' || (character == utf8.RuneError && width == 1):
			encodedBytes += maxJSONEscapeBytes
		default:
			encodedBytes += width
		}
		if encodedBytes > maxDeltaContentBytes {
			return offset
		}
		offset += width
	}
	return len(text)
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

// The bridge owns one turn. Keep a separate terminal budget so noisy
// commands cannot consume the entire response budget.
func (s *outputStream) terminal(text string) {
	const budget = 64 * 1024
	s.mutex.Lock()
	defer s.mutex.Unlock()
	remaining := budget - s.terminalBytes
	if remaining < 0 || text == "" {
		return
	}
	if len(text) > remaining {
		for remaining > 0 && !utf8.RuneStart(text[remaining]) {
			remaining--
		}
		text = text[:remaining] + "\n[Output truncated]\n"
		s.terminalBytes = budget + 1
	} else {
		s.terminalBytes += len(text)
	}
	s.enqueueLocked(outputMessage{Type: "terminal", Text: text})
}

func (s *outputStream) activitySink(freshThread bool) func(appserversupervisor.TransientActivity) {
	// The protocol reader delivers snapshots serially for this invocation.
	var lastCall appserversupervisor.TransientActivity
	alerted := false
	return func(activity appserversupervisor.TransientActivity) {
		if activity.RateLimitReached {
			if !alerted {
				alerted = true
				s.write(outputMessage{Type: "rate_limit_reached"})
			}
			return
		}
		// Resumed and forked threads may include earlier turns in their totals.
		if !freshThread {
			activity.ThreadTokens = nil
		}
		if activity.UsageTotalOnly {
			// Reissue the last display counts without run_tokens to revoke
			// the previous estimate. Never invent counts for a first update.
			if lastCall.ThreadTokens != nil || lastCall.ModelContextWindow != nil {
				lastCall.ThreadTokens = nil
				lastCall.ModelContextWindow = nil
				s.activity(lastCall)
			}
			return
		}
		if activity.InputTokens != nil && activity.OutputTokens != nil {
			lastCall = activity
		}
		s.activity(activity)
	}
}

func (s *outputStream) activity(activity appserversupervisor.TransientActivity) {
	switch {
	case activity.Delta != "":
		s.write(outputMessage{Type: "delta", Text: activity.Delta})
	case activity.Tool != "":
		s.write(outputMessage{Type: "tool", Text: activity.Tool})
	case activity.InputTokens != nil && activity.OutputTokens != nil:
		s.write(outputMessage{
			Type: "usage", Input: activity.InputTokens, Output: activity.OutputTokens,
			CachedInput: activity.CachedInputTokens, ReasoningOutput: activity.ReasoningOutputTokens,
			RunTokens: activity.ThreadTokens, ContextWindow: activity.ModelContextWindow,
		})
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

var errRequestFields = errors.New("invalid or duplicate request field")

func uniqueRequestFields(raw []byte) (map[string]json.RawMessage, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return nil, errRequestFields
	}
	fields := make(map[string]json.RawMessage)
	for decoder.More() {
		token, err := decoder.Token()
		key, ok := token.(string)
		if err != nil || !ok || fields[key] != nil {
			return nil, errRequestFields
		}
		var value json.RawMessage
		if decoder.Decode(&value) != nil || bytes.Equal(value, []byte("null")) {
			return nil, errRequestFields
		}
		fields[key] = value
	}
	return fields, nil
}
