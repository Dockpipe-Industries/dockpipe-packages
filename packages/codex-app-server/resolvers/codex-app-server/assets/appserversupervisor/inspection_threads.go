package appserversupervisor

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	maxInspectionThreads       = 32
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
	Turns     json.RawMessage `json:"turns"`
}

func (s *Supervisor) inspectThreadList(ctx context.Context, client *protocolClient, workspace string, request InspectionRequest) ([]InspectionOption, error) {
	params := map[string]any{
		"cwd": workspace, "limit": maxInspectionThreads, "useStateDbOnly": true,
		"sortKey": "updated_at", "sortDirection": "desc", "archived": request.Section == InspectArchivedThreads,
	}
	if request.Search != "" {
		params["searchTerm"] = request.Search
	}
	result, err := s.lifecycleRequest(ctx, client, "thread/list", params)
	if err != nil {
		return nil, err
	}
	return projectInspectionThreads(result, workspace)
}

func projectInspectionThreads(raw json.RawMessage, workspace string) ([]InspectionOption, error) {
	var response struct {
		Data []json.RawMessage `json:"data"`
	}
	if !utf8.Valid(raw) || !uniqueJSONObjectKeys(raw, "data") || json.Unmarshal(raw, &response) != nil ||
		response.Data == nil || len(response.Data) > maxInspectionThreads {
		return nil, errInspectionResponse
	}
	options := make([]InspectionOption, 0, len(response.Data))
	seen := make(map[string]bool, len(response.Data))
	for _, row := range response.Data {
		thread, err := decodeInspectionThread(row)
		if err != nil {
			return nil, errInspectionResponse
		}
		if _, valid := boundedLocalPath(thread.Cwd); !valid {
			return nil, errInspectionResponse
		}
		if thread.Cwd != workspace {
			continue
		}
		// Bound timestamps to the UTC range represented by RFC3339.
		const maxUnixSecond = 253402300799
		if !validID(thread.ID) || seen[thread.ID] || thread.UpdatedAt == nil ||
			*thread.UpdatedAt < 0 || *thread.UpdatedAt > maxUnixSecond {
			return nil, errInspectionResponse
		}
		seen[thread.ID] = true
		title := inspectionThreadTitle(thread.Name, maxInspectionThreadTitle)
		if title == "" {
			title = inspectionThreadTitle(thread.Preview, maxInspectionThreadPreview)
		}
		if title == "" {
			title = "Untitled thread"
		}
		updated := time.Unix(*thread.UpdatedAt, 0).UTC().Format(time.RFC3339)
		options = append(options, InspectionOption{ID: thread.ID, Text: title + "\n" + updated})
	}
	return options, nil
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

func (s *Supervisor) inspectThreadMessages(ctx context.Context, client *protocolClient, workspace, threadID string) ([]InspectionOption, error) {
	metadata, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{"threadId": threadID, "includeTurns": false})
	if err != nil {
		return nil, err
	}
	thread, err := scopedInspectionThread(metadata, workspace, threadID)
	if err != nil {
		return nil, err
	}
	if len(thread.Turns) != 0 {
		var turns []json.RawMessage
		if json.Unmarshal(thread.Turns, &turns) != nil || turns == nil || len(turns) != 0 {
			return nil, errInspectionResponse
		}
	}
	history, err := s.lifecycleRequest(ctx, client, "thread/read", map[string]any{"threadId": threadID, "includeTurns": true})
	if err != nil {
		return nil, err
	}
	thread, err = scopedInspectionThread(history, workspace, threadID)
	if err != nil {
		return nil, err
	}
	return projectInspectionThreadMessages(thread.Turns)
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
	if !uniqueJSONObjectKeys(raw, "id", "cwd", "name", "preview", "updatedAt", "turns") || json.Unmarshal(raw, &thread) != nil {
		return inspectionThread{}, errInspectionResponse
	}
	return thread, nil
}

type inspectionMessage struct {
	role string
	text string
}

func projectInspectionThreadMessages(raw json.RawMessage) ([]InspectionOption, error) {
	var turns []json.RawMessage
	if json.Unmarshal(raw, &turns) != nil || turns == nil {
		return nil, errInspectionResponse
	}
	var recent [maxInspectionRows]inspectionMessage
	count := 0
	for _, entry := range turns {
		var turn struct {
			Items []json.RawMessage `json:"items"`
		}
		if !uniqueJSONObjectKeys(entry, "items") || json.Unmarshal(entry, &turn) != nil || turn.Items == nil {
			return nil, errInspectionResponse
		}
		for _, item := range turn.Items {
			message, err := inspectionThreadMessage(item)
			if err != nil {
				return nil, err
			}
			if message.text != "" {
				recent[count%len(recent)] = message
				count++
			}
		}
	}
	first := max(0, count-len(recent))
	options := make([]InspectionOption, 0, count-first)
	for index := first; index < count; index++ {
		message := recent[index%len(recent)]
		options = append(options, InspectionOption{ID: fmt.Sprintf("%s-%d", message.role, index-first+1), Text: message.text})
	}
	return options, nil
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
	if len(message.text) > maxInspectionMessageBytes {
		const marker = "\n[Message truncated]"
		remaining := maxInspectionMessageBytes - len(marker)
		prefix := inspectionTextPrefix(message.text, remaining)
		if strings.TrimSpace(prefix) == "" {
			prefix = inspectionTextPrefix(strings.TrimLeftFunc(message.text, unicode.IsSpace), remaining)
		}
		message.text = prefix + marker
	}
	return message, nil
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
