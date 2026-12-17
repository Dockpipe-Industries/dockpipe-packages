package appserversupervisor

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

func (s *Supervisor) searchInspectedThreads(ctx context.Context,
	client *protocolClient,
	workspace, search string,
	candidates InspectionPage,
) (InspectionPage, error) {
	page := InspectionPage{
		Options:    make([]InspectionOption, 0, len(candidates.Options)),
		NextCursor: candidates.NextCursor,
	}
	foldedSearch := inspectionSimpleFold(search)
	for _, thread := range candidates.Options {
		turns, err := s.readInspectionThreadHistory(ctx, client, workspace, thread.ID)
		if err != nil {
			return InspectionPage{}, err
		}
		excerpt, err := latestInspectionMatch(turns, foldedSearch)
		if err != nil {
			return InspectionPage{}, err
		}
		if excerpt != "" {
			thread.Text += "\n" + excerpt
			page.Options = append(page.Options, thread)
		}
	}
	return page, nil
}

func latestInspectionMatch(turns json.RawMessage, foldedSearch string) (string, error) {
	var latest inspectionMessage
	var count, matchStart, matchEnd int
	err := visitInspectionThreadMessages(turns, func(message inspectionMessage) {
		start, end, matched := findInspectionMatch(message.text, foldedSearch)
		if matched {
			count++
			latest, matchStart, matchEnd = message, start, end
		}
	})
	if err != nil || count == 0 {
		return "", err
	}
	speaker := "Assistant"
	if latest.role == "user" {
		speaker = "User"
	}
	label := "1 message"
	if count > 1 {
		label = strconv.Itoa(count) + " messages"
	}
	excerpt := inspectionMatchExcerpt(latest.text, matchStart, matchEnd)
	return label + " · " + speaker + " · " + excerpt, nil
}

func inspectionMatchExcerpt(text string, start, end int) string {
	const contextRunes = 50
	for count := 0; start > 0 && count < contextRunes; count++ {
		_, width := utf8.DecodeLastRuneInString(text[:start])
		start -= width
	}
	for count := 0; end < len(text) && count < contextRunes; count++ {
		_, width := utf8.DecodeRuneInString(text[end:])
		end += width
	}
	excerpt := text[start:end]
	if start > 0 {
		excerpt = "…" + excerpt
	}
	if end < len(text) {
		excerpt += "…"
	}
	return excerpt
}

func inspectionSimpleFold(text string) string {
	return strings.Map(func(original rune) rune {
		representative := original
		for folded := unicode.SimpleFold(original); folded != original; folded = unicode.SimpleFold(folded) {
			representative = min(representative, folded)
		}
		return representative
	}, text)
}

// Simple folding maps one rune to one rune, but their UTF-8 byte widths may
// differ. Convert the folded match back to byte offsets in the original text.
func findInspectionMatch(text, foldedSearch string) (start, end int, matched bool) {
	folded := inspectionSimpleFold(text)
	offset := strings.Index(folded, foldedSearch)
	if offset < 0 {
		return 0, 0, false
	}
	matchStart := utf8.RuneCountInString(folded[:offset])
	matchEnd := matchStart + utf8.RuneCountInString(foldedSearch)
	position := 0
	for offset := range text {
		if position == matchStart {
			start = offset
		}
		if position == matchEnd {
			return start, offset, true
		}
		position++
	}
	return start, len(text), true
}

// The validated query is at most 256 bytes. Every excerpt has ample space to
// show the complete original match, including wider members of a fold class.
func cropInspectionMatch(text string, matchStart, matchEnd, maximum int) string {
	if len(text) <= maximum {
		return text
	}
	const marker = "…"
	contextBytes := maximum - (matchEnd - matchStart) - 2*len(marker)
	start := max(0, matchStart-contextBytes/2)
	for !utf8.RuneStart(text[start]) {
		start++
	}
	prefix := ""
	if start > 0 {
		prefix = marker
	}
	remaining := maximum - len(prefix)
	suffix := ""
	if len(text)-start > remaining {
		suffix = marker
		remaining -= len(suffix)
	}
	return prefix + inspectionTextPrefix(text[start:], remaining) + suffix
}
