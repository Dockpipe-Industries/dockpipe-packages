package appserversupervisor

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
)

// The scope cannot collide with a message search, which rejects NUL.
const forkPointScope = "\x00fork_points"

type forkHistory struct {
	digest    [sha256.Size]byte
	ids       []string
	points    []InspectionOption
	positions map[string]int
}

// A reviewed point binds the workspace, parent, history and inclusive endpoint.
// Only a short text preview and opaque selection cross the inspection boundary.
func inspectForkHistory(raw json.RawMessage, workspace, parent string) (forkHistory, error) {
	var turns []json.RawMessage
	if json.Unmarshal(raw, &turns) != nil || turns == nil || len(turns) > maxCopiedTurnIDs {
		return forkHistory{}, errInspectionResponse
	}
	history := forkHistory{digest: sha256.Sum256(raw), positions: make(map[string]int)}
	scope := inspectionHistoryScope(workspace, parent, forkPointScope)
	seen := make(map[string]bool)
	for index, entry := range turns {
		var turn struct {
			ID     string            `json:"id"`
			Status string            `json:"status"`
			Items  []json.RawMessage `json:"items"`
		}
		if !uniqueJSONObjectKeys(entry, "id", "status", "items") || json.Unmarshal(entry, &turn) != nil ||
			!validID(turn.ID) || seen[turn.ID] || turn.Items == nil {
			return forkHistory{}, errInspectionResponse
		}
		seen[turn.ID] = true
		history.ids = append(history.ids, turn.ID)
		if turn.Status != "completed" {
			continue
		}
		preview := ""
		for _, item := range turn.Items {
			message, err := inspectionThreadMessage(item)
			if err != nil {
				return forkHistory{}, err
			}
			if message.role == "user" && message.text != "" {
				preview = inspectionThreadTitle(message.text, 320)
				break
			}
		}
		if preview == "" {
			preview = "No text prompt"
		}
		key := sha256.Sum256([]byte(fmt.Sprintf("%x:%x:%d", scope, history.digest, index)))
		id := fmt.Sprintf("point-%x", key)
		history.positions[id] = index
		history.points = append(history.points, InspectionOption{ID: id, Text: fmt.Sprintf("Turn %d · %s", index+1, preview)})
	}
	return history, nil
}

func (history forkHistory) page(workspace, parent string, cursor inspectionHistoryCursor) (InspectionPage, error) {
	end := len(history.points)
	if cursor.end != 0 {
		if cursor.digest != history.digest || cursor.end >= end || (end-cursor.end)%maxInspectionRows != 0 {
			return InspectionPage{}, ErrInspectionCursor
		}
		end = cursor.end
	}
	first := max(0, end-maxInspectionRows)
	page := InspectionPage{Options: history.points[first:end]}
	if first > 0 {
		page.NextCursor = encodeInspectionHistoryCursor(workspace, parent, forkPointScope, history.digest, first)
	}
	return page, nil
}
