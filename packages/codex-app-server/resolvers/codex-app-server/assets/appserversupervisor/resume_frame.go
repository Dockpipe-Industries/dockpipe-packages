package appserversupervisor

import (
	"bufio"
	"bytes"
	"encoding/json"
)

const (
	maxFrameBytes     = 1 << 20
	maxWireFrameBytes = 16 << 20
)

// A later cancelled turn can leave an earlier turn as the owner of restored
// usage. Keep only distinct IDs, bounded separately from the wire frame.
const maxCopiedTurnIDs = 4096

func copiedTurnIDs(history json.RawMessage) (map[string]bool, bool) {
	if len(history) == 0 {
		return nil, true
	}
	decoder := json.NewDecoder(bytes.NewReader(history))
	if token, err := decoder.Token(); err != nil || token != json.Delim('[') {
		return nil, false
	}
	ids := make(map[string]bool)
	var raw json.RawMessage
	for decoder.More() {
		var turn struct {
			ID string `json:"id"`
		}
		if decoder.Decode(&raw) != nil || !uniqueJSONObjectKeys(raw, "id") ||
			json.Unmarshal(raw, &turn) != nil || !validID(turn.ID) || ids[turn.ID] || len(ids) >= maxCopiedTurnIDs {
			return nil, false
		}
		ids[turn.ID] = true
	}
	return ids, true
}

// Stable resume and fork replies include saved turns. Only a reply to the
// outstanding request can use the additional history budget. Discard the
// history before policy checks and never replay it into conversation events.
func carriesThreadHistory(method string) bool {
	return method == "thread/resume" || method == "thread/fork"
}

func (c *protocolClient) projectHistory(frame []byte) ([]byte, bool) {
	var envelope struct {
		ID     uint64          `json:"id"`
		Result json.RawMessage `json:"result"`
	}
	if !c.stableWire || len(frame) >= maxWireFrameBytes || json.Unmarshal(frame, &envelope) != nil {
		return nil, false
	}
	c.mu.Lock()
	pending := c.pending[envelope.ID]
	c.mu.Unlock()
	if !carriesThreadHistory(pending.method) || len(envelope.Result) == 0 {
		return nil, false
	}

	var result struct {
		Thread struct {
			Turns json.RawMessage `json:"turns"`
		} `json:"thread"`
	}
	if json.Unmarshal(envelope.Result, &result) != nil {
		return nil, false
	}
	history := result.Thread.Turns
	if len(history) < 2 || history[0] != '[' || len(frame)-len(history)+2 >= maxFrameBytes {
		return nil, false
	}
	offset := bytes.Index(frame, history)
	if offset < 0 || bytes.LastIndex(frame, history) != offset {
		return nil, false
	}
	replacement := []byte("[]")
	if pending.method == "thread/fork" {
		ids, ok := copiedTurnIDs(history)
		if !ok {
			return nil, false
		}
		turns := make([]map[string]string, 0, len(ids))
		for id := range ids {
			turns = append(turns, map[string]string{"id": id})
		}
		replacement, _ = json.Marshal(turns)
	}
	size := len(frame) - len(history) + len(replacement)
	if size >= maxFrameBytes {
		return nil, false
	}
	projected := make([]byte, 0, size)
	projected = append(projected, frame[:offset]...)
	projected = append(projected, replacement...)
	projected = append(projected, frame[offset+len(history):]...)
	return projected, true
}

// Scanner keeps the unconsumed prefix on partial reads, even when it
// reallocates the underlying buffer. Remember only its length.
func (c *protocolClient) frameSplitter() bufio.SplitFunc {
	checked := 0
	return func(data []byte, atEOF bool) (int, []byte, error) {
		newline := bytes.IndexByte(data[checked:], '\n')
		if newline >= 0 || atEOF {
			end := len(data)
			advance := end
			if newline >= 0 {
				end = checked + newline
				advance = end + 1
			}
			checked = 0
			if advance == 0 {
				return 0, nil, nil
			}
			if end > 0 && data[end-1] == '\r' {
				end--
			}
			return advance, data[:end], nil
		}
		checked = len(data)
		// The final CR may be half of a split CRLF delimiter.
		if checked < maxFrameBytes || (checked == maxFrameBytes && data[checked-1] == '\r') {
			return 0, nil, nil
		}
		c.mu.Lock()
		defer c.mu.Unlock()
		if checked <= c.echoLimit {
			return 0, nil, nil
		}
		for _, request := range c.pending {
			if c.stableWire && carriesThreadHistory(request.method) {
				return 0, nil, nil
			}
		}
		return 0, nil, bufio.ErrTooLong
	}
}
