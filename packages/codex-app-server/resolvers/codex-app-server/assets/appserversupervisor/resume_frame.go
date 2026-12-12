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

// Stable thread/resume includes the saved turns. Only a reply to that
// outstanding request can exceed the ordinary metadata limit. Discard the
// history before policy checks and never replay it into conversation events.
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
	if pending.method != "thread/resume" || len(envelope.Result) == 0 {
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
	projected := make([]byte, 0, len(frame)-len(history)+2)
	projected = append(projected, frame[:offset]...)
	projected = append(projected, '[', ']')
	projected = append(projected, frame[offset+len(history):]...)
	return projected, true
}

func (c *protocolClient) splitFrame(data []byte, atEOF bool) (int, []byte, error) {
	advance, frame, err := bufio.ScanLines(data, atEOF)
	if err != nil || frame != nil || len(data) < maxFrameBytes {
		return advance, frame, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, request := range c.pending {
		if c.stableWire && request.method == "thread/resume" {
			return 0, nil, nil
		}
	}
	return 0, nil, bufio.ErrTooLong
}
