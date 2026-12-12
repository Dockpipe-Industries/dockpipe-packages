package appserversupervisor

import "encoding/json"

// Native item notifications repeat the JSON-escaped prompt and data URLs.
// Reserve room for the item IDs and timestamps, including when a steer
// is sent before the original prompt's completed notification arrives.
const echoMetadataBytes = 4096
const echoContentStructureBytes = 512
const maxEchoBytes = 6*maxTransientPromptBytes + maxInlineImagesBase64 + echoContentStructureBytes + echoMetadataBytes

func (c *protocolClient) allowInputEcho(method string, sentBytes int) {
	if !c.stableWire || (method != "turn/start" && method != "turn/steer") {
		return
	}
	limit := min(sentBytes+echoMetadataBytes, maxEchoBytes)
	if limit < maxFrameBytes {
		return
	}
	c.mu.Lock()
	c.echoLimit = max(c.echoLimit, limit)
	c.mu.Unlock()
}

// Only content can exceed the ordinary limit. Keep the complete frame for
// the existing envelope, reroute, shape and lifecycle checks before stripping.
func (c *protocolClient) largeInputEcho(frame []byte) bool {
	c.mu.Lock()
	limit := c.echoLimit
	c.mu.Unlock()
	if len(frame) > limit {
		return false
	}
	var notification struct {
		Method string `json:"method"`
		Params struct {
			Item struct {
				Type    string          `json:"type"`
				Content json.RawMessage `json:"content"`
			} `json:"item"`
		} `json:"params"`
	}
	if json.Unmarshal(frame, &notification) != nil {
		return false
	}
	if notification.Method != "item/started" && notification.Method != "item/completed" {
		return false
	}
	item := notification.Params.Item
	return item.Type == "userMessage" && len(item.Content) >= 2 && item.Content[0] == '[' &&
		len(frame)-len(item.Content) <= echoMetadataBytes
}
