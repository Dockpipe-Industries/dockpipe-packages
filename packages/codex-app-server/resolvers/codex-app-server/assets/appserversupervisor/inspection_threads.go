package appserversupervisor

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	maxInspectionThreads       = 32
	maxInspectionSearchThreads = 8
	maxInspectionThreadTitle   = 256
	maxInspectionThreadPreview = 160
	maxInspectionMessageBytes  = 4096
)

type inspectionThread struct {
	ID        string          `json:"id"`
	Cwd       string          `json:"cwd"`
	Name      string          `json:"name"`
	Preview   string          `json:"preview"`
	UpdatedAt *int64          `json:"updatedAt"`
	Status    json.RawMessage `json:"status"`
	Turns     json.RawMessage `json:"turns"`
}

func (s *Supervisor) inspectThreadList(ctx context.Context,
	client *protocolClient,
	workspace string,
	request InspectionRequest,
	cursor string,
) (InspectionPage, error) {
	searchMessages := request.Section == InspectSearchThreads || request.Section == InspectSearchArchivedThreads
	limit := maxInspectionThreads
	if searchMessages {
		limit = maxInspectionSearchThreads
	}
	archived := request.Section == InspectArchivedThreads || request.Section == InspectSearchArchivedThreads
	params := map[string]any{
		"cwd": workspace, "limit": limit, "useStateDbOnly": true,
		"sortKey": "updated_at", "sortDirection": "desc", "archived": archived,
	}
	if request.Search != "" && !searchMessages {
		params["searchTerm"] = request.Search
	}
	if cursor != "" {
		params["cursor"] = cursor
	}
	result, err := s.lifecycleRequest(ctx, client, "thread/list", params)
	if err != nil {
		return InspectionPage{}, err
	}
	page, err := projectInspectionThreads(result, workspace, limit)
	if err != nil {
		return InspectionPage{}, err
	}
	if cursor != "" && page.NextCursor == cursor {
		return InspectionPage{}, errInspectionResponse
	}
	if searchMessages {
		return s.searchInspectedThreads(ctx, client, workspace, request.Search, page)
	}
	return page, nil
}

func projectInspectionThreads(raw json.RawMessage, workspace string, limit int) (InspectionPage, error) {
	var response struct {
		Data       []json.RawMessage `json:"data"`
		NextCursor *string           `json:"nextCursor"`
	}
	if !utf8.Valid(raw) || !uniqueJSONObjectKeys(raw, "data", "nextCursor") || json.Unmarshal(raw, &response) != nil ||
		response.Data == nil || len(response.Data) > limit {
		return InspectionPage{}, errInspectionResponse
	}
	var nextCursor string
	if response.NextCursor != nil {
		nextCursor = *response.NextCursor
		if !validInspectionCursor(nextCursor) {
			return InspectionPage{}, errInspectionResponse
		}
	}
	options := make([]InspectionOption, 0, len(response.Data))
	seen := make(map[string]bool, len(response.Data))
	for _, row := range response.Data {
		thread, err := decodeInspectionThread(row)
		if err != nil {
			return InspectionPage{}, errInspectionResponse
		}
		if _, valid := boundedLocalPath(thread.Cwd); !valid {
			return InspectionPage{}, errInspectionResponse
		}
		if thread.Cwd != workspace {
			continue
		}
		// Bound timestamps to the UTC range represented by RFC3339.
		const maxUnixSecond = 253402300799
		if !validID(thread.ID) || seen[thread.ID] || thread.UpdatedAt == nil ||
			*thread.UpdatedAt < 0 || *thread.UpdatedAt > maxUnixSecond {
			return InspectionPage{}, errInspectionResponse
		}
		seen[thread.ID] = true
		updated := time.Unix(*thread.UpdatedAt, 0).UTC().Format(time.RFC3339)
		options = append(options, InspectionOption{ID: thread.ID, Text: thread.displayTitle() + "\n" + updated})
	}
	return InspectionPage{Options: options, NextCursor: nextCursor}, nil
}

func (thread inspectionThread) displayTitle() string {
	if title := inspectionThreadTitle(thread.Name, maxInspectionThreadTitle); title != "" {
		return title
	}
	if title := inspectionThreadTitle(thread.Preview, maxInspectionThreadPreview); title != "" {
		return title
	}
	return "Untitled thread"
}

func inspectionThreadTitle(text string, maximum int) string {
	if end := strings.IndexAny(text, "\r\n\u0085\u2028\u2029"); end >= 0 {
		text = text[:end]
	}
	if !validToolText(text, len(text)) {
		return ""
	}
	text = strings.Join(strings.Fields(text), " ")
	return strings.TrimSpace(inspectionTextPrefix(text, maximum))
}

func (s *Supervisor) inspectThreadMessages(ctx context.Context,
	client *protocolClient,
	workspace string,
	request InspectionRequest,
	cursor inspectionHistoryCursor,
) (InspectionPage, error) {
	turns, err := s.readInspectionThreadHistory(ctx, client, workspace, request.Thread)
	if err != nil {
		return InspectionPage{}, err
	}
	return projectInspectionThreadMessages(turns, workspace, request.Thread, request.Search, cursor)
}

func (s *Supervisor) verifyInspectionThread(ctx context.Context,
	client *protocolClient,
	workspace, threadID string,
) error {
	metadata, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{"threadId": threadID, "includeTurns": false})
	if err != nil {
		return err
	}
	thread, err := scopedInspectionThread(metadata, workspace, threadID)
	if err != nil || !emptyInspectionTurns(thread.Turns) {
		return errInspectionResponse
	}
	return nil
}

func (s *Supervisor) readInspectionThreadHistory(ctx context.Context,
	client *protocolClient,
	workspace, threadID string,
) (json.RawMessage, error) {
	if err := s.verifyInspectionThread(ctx, client, workspace, threadID); err != nil {
		return nil, err
	}
	history, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{"threadId": threadID, "includeTurns": true})
	if err != nil {
		return nil, err
	}
	thread, err := scopedInspectionThread(history, workspace, threadID)
	if err != nil {
		return nil, err
	}
	return thread.Turns, nil
}

func emptyInspectionTurns(raw json.RawMessage) bool {
	if len(raw) == 0 {
		return true
	}
	var turns []json.RawMessage
	return json.Unmarshal(raw, &turns) == nil && turns != nil && len(turns) == 0
}

func scopedInspectionThread(raw json.RawMessage, workspace, threadID string) (inspectionThread, error) {
	var response struct {
		Thread json.RawMessage `json:"thread"`
	}
	if !utf8.Valid(raw) || !uniqueJSONObjectKeys(raw, "thread") || json.Unmarshal(raw, &response) != nil {
		return inspectionThread{}, errInspectionResponse
	}
	thread, err := decodeInspectionThread(response.Thread)
	if err != nil || thread.ID != threadID || thread.Cwd != workspace {
		return inspectionThread{}, errInspectionResponse
	}
	return thread, nil
}

func decodeInspectionThread(raw json.RawMessage) (inspectionThread, error) {
	var thread inspectionThread
	if !uniqueJSONObjectKeys(raw, "id", "cwd", "name", "preview", "updatedAt", "status", "turns") || json.Unmarshal(raw, &thread) != nil {
		return inspectionThread{}, errInspectionResponse
	}
	return thread, nil
}

type inspectionMessage struct {
	role string
	text string
}

func projectInspectionThreadMessages(raw json.RawMessage,
	workspace, threadID, search string,
	cursor inspectionHistoryCursor,
) (InspectionPage, error) {
	digest := sha256.Sum256(raw)
	if cursor.end != 0 && cursor.digest != digest {
		return InspectionPage{}, ErrInspectionCursor
	}
	var recent [maxInspectionRows]inspectionMessage
	foldedSearch := inspectionSimpleFold(search)
	count := 0
	err := visitInspectionThreadMessages(raw, func(message inspectionMessage) {
		keep := cursor.end == 0 || count < cursor.end
		if search != "" {
			start, end, matched := findInspectionMatch(message.text, foldedSearch)
			if !matched {
				return
			}
			if keep {
				message.text = cropInspectionMatch(message.text, start, end, maxInspectionMessageBytes)
			}
		} else if keep {
			message.text = truncateInspectionMessage(message.text)
		}
		if keep {
			recent[count%len(recent)] = message
		}
		count++
	})
	if err != nil {
		return InspectionPage{}, err
	}
	end := count
	if cursor.end != 0 {
		if cursor.end >= count || (count-cursor.end)%len(recent) != 0 {
			return InspectionPage{}, ErrInspectionCursor
		}
		end = cursor.end
	}
	first := max(0, end-len(recent))
	page := InspectionPage{Options: make([]InspectionOption, 0, end-first)}
	for index := first; index < end; index++ {
		message := recent[index%len(recent)]
		position := count - end + index - first + 1
		page.Options = append(page.Options, InspectionOption{ID: fmt.Sprintf("%s-%d", message.role, position), Text: message.text})
	}
	if first > 0 {
		page.NextCursor = encodeInspectionHistoryCursor(workspace, threadID, search, digest, first)
	}
	return page, nil
}

// visitInspectionThreadMessages validates all turns and text items before the
// caller can return a projected page. Keep complete text until it is matched.
func visitInspectionThreadMessages(raw json.RawMessage, visit func(inspectionMessage)) error {
	var turns []json.RawMessage
	if !utf8.Valid(raw) || json.Unmarshal(raw, &turns) != nil || turns == nil {
		return errInspectionResponse
	}
	for _, entry := range turns {
		var turn struct {
			Items []json.RawMessage `json:"items"`
		}
		if !uniqueJSONObjectKeys(entry, "items") || json.Unmarshal(entry, &turn) != nil || turn.Items == nil {
			return errInspectionResponse
		}
		for _, item := range turn.Items {
			message, err := inspectionThreadMessage(item)
			if err != nil {
				return err
			}
			if message.text != "" {
				visit(message)
			}
		}
	}
	return nil
}

func inspectionThreadMessage(raw json.RawMessage) (inspectionMessage, error) {
	var item struct {
		Type    string          `json:"type"`
		Text    *string         `json:"text"`
		Content json.RawMessage `json:"content"`
	}
	if !uniqueJSONObjectKeys(raw, "type", "text", "content") || json.Unmarshal(raw, &item) != nil || item.Type == "" {
		return inspectionMessage{}, errInspectionResponse
	}
	var message inspectionMessage
	switch item.Type {
	case "agentMessage":
		if item.Text == nil || !validToolText(*item.Text, len(*item.Text)) {
			return inspectionMessage{}, errInspectionResponse
		}
		message = inspectionMessage{role: "assistant", text: *item.Text}
	case "userMessage":
		text, err := inspectionUserMessageText(item.Content)
		if err != nil {
			return inspectionMessage{}, err
		}
		message = inspectionMessage{role: "user", text: text}
	}
	if strings.TrimSpace(message.text) == "" {
		return inspectionMessage{}, nil
	}
	return message, nil
}

func truncateInspectionMessage(text string) string {
	if len(text) <= maxInspectionMessageBytes {
		return text
	}
	const marker = "\n[Message truncated]"
	remaining := maxInspectionMessageBytes - len(marker)
	prefix := inspectionTextPrefix(text, remaining)
	if strings.TrimSpace(prefix) == "" {
		prefix = inspectionTextPrefix(strings.TrimLeftFunc(text, unicode.IsSpace), remaining)
	}
	return prefix + marker
}

func inspectionUserMessageText(raw json.RawMessage) (string, error) {
	var parts []json.RawMessage
	if json.Unmarshal(raw, &parts) != nil || parts == nil {
		return "", errInspectionResponse
	}
	var text strings.Builder
	for _, entry := range parts {
		var part struct {
			Type string  `json:"type"`
			Text *string `json:"text"`
		}
		if !uniqueJSONObjectKeys(entry, "type", "text") || json.Unmarshal(entry, &part) != nil || part.Type == "" {
			return "", errInspectionResponse
		}
		if part.Type != "text" {
			continue
		}
		if part.Text == nil || !validToolText(*part.Text, len(*part.Text)) {
			return "", errInspectionResponse
		}
		if text.Len() > 0 {
			text.WriteByte('\n')
		}
		text.WriteString(*part.Text)
	}
	return text.String(), nil
}

func inspectionTextPrefix(text string, maximum int) string {
	if len(text) <= maximum {
		return text
	}
	for !utf8.RuneStart(text[maximum]) {
		maximum--
	}
	return text[:maximum]
}
