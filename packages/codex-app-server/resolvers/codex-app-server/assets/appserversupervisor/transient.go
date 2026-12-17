package appserversupervisor

import (
	"errors"
	"strings"
	"unicode"
	"unicode/utf8"
)

const maxTransientToolBytes = 8 * 1024

type planStep struct {
	Step   string `json:"step"`
	Status string `json:"status"`
}

func validToolText(text string, maximum int) bool {
	if len(text) > maximum || !utf8.ValidString(text) {
		return false
	}
	for _, value := range text {
		if (unicode.IsControl(value) && value != '\n' && value != '\r' && value != '\t') || unicode.Is(unicode.Bidi_Control, value) {
			return false
		}
	}
	return true
}

func projectPlan(explanation string, plan []planStep) string {
	if len(plan) == 0 || len(plan) > 30 || !validToolText(explanation, 1024) {
		return ""
	}
	var text strings.Builder
	// Only the bounded step rows precede the explanation delimiter.
	text.WriteString("Plan update v1")
	for _, item := range plan {
		if !validToolText(item.Step, 512) || strings.ContainsAny(item.Step, "\r\n\u2028\u2029") || strings.TrimSpace(item.Step) == "" {
			return ""
		}
		switch item.Status {
		case "pending", "inProgress", "completed":
		default:
			return ""
		}
		text.WriteString("\n- [")
		text.WriteString(item.Status)
		text.WriteString("] ")
		text.WriteString(item.Step)
	}
	if explanation != "" {
		text.WriteString("\nExplanation\n")
		text.WriteString(explanation)
	}
	if text.Len() > maxTransientToolBytes {
		return ""
	}
	return text.String()
}

// publishTransientUpdateLocked forwards an in-turn preview outside the state
// lock. It carries no authority and does not enter audit or recovery.
func (s *Supervisor) publishTransientUpdateLocked(activity TransientActivity) DisconnectReason {
	if s.activitySink != nil && activity.Tool != "" {
		s.mu.Unlock()
		s.activitySink(activity)
		s.mu.Lock()
	}
	return ""
}

// TransientActivity is the bounded Agents projection of one validated live
// notification. It is deliberately absent from supervisor events and stores.
type TransientActivity struct {
	Delta                 string
	Tool                  string
	InputTokens           *uint64
	OutputTokens          *uint64
	CachedInputTokens     *uint64
	ReasoningOutputTokens *uint64
	ModelContextWindow    *uint64
	ThreadTokens          *uint64
	UsageTotalOnly        bool
	RateLimitReached      bool
}

func (a TransientActivity) hasValue() bool {
	return a.Delta != "" || a.Tool != "" || a.RateLimitReached || a.UsageTotalOnly || (a.InputTokens != nil && a.OutputTokens != nil)
}

func transientToolLabel(itemType string) string {
	switch itemType {
	case "commandExecution":
		return "Command execution"
	case "fileChange":
		return "File change"
	case "mcpToolCall":
		return "MCP tool call"
	default:
		return ""
	}
}

// SetActivitySink installs a live observer before the child starts. The sink
// runs synchronously on the protocol reader and must return promptly.
func (s *Supervisor) SetActivitySink(sink func(TransientActivity)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.started {
		return errors.New("the activity sink must be installed before startup")
	}
	s.activitySink = sink
	return nil
}

// SetTurnWrittenSink installs a synchronous callback for complete prompt
// and review writes. Detached reviews report only the validated child ID
// after the reply. All callbacks precede buffered activity and must return
// promptly without reentering the supervisor. Delivery is not evidence
// of completion or resumability.
func (s *Supervisor) SetTurnWrittenSink(sink func(string)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.started || sink == nil {
		return errors.New("the turn write sink must be installed before startup")
	}
	s.turnWrittenSink = sink
	return nil
}
