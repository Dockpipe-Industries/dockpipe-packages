package appserversupervisor

import (
	"errors"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// SetTerminalSink explicitly opts a stable-wire consumer into potentially
// sensitive command output. No terminal content enters durable events or audit.
// Like the activity sink, this callback runs in publication order.
func (s *Supervisor) SetTerminalSink(sink func(string)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.started || !s.initialization.StableWire || sink == nil {
		return errors.New("terminal output requires a stable session before startup")
	}
	s.terminalSink = sink
	return nil
}

func terminalCompletion(params eventParams, streamed bool) string {
	text := ""
	if !streamed {
		text = params.Item.AggregatedOutput
	}
	status := params.Item.Status
	if params.Item.ExitCode != nil {
		status += ", exit " + strconv.Itoa(*params.Item.ExitCode)
	}
	return text + "\n[Command " + status + "]\n"
}

// Keep line breaks and tabs but never forward escape or bidirectional
// controls. The bridge renders output as text and offers no input channel.
func emitTerminal(sink func(string), text string) {
	text = strings.Map(func(value rune) rune {
		if value == '\r' {
			return '\n'
		}
		if value == '\n' || value == '\t' {
			return value
		}
		if unicode.IsControl(value) || unicode.Is(unicode.Bidi_Control, value) {
			return utf8.RuneError
		}
		return value
	}, strings.ReplaceAll(text, "\r\n", "\n"))
	for text != "" {
		size := min(len(text), maxTransientToolBytes)
		for size < len(text) && !utf8.RuneStart(text[size]) {
			size--
		}
		sink(text[:size])
		text = text[size:]
	}
}
