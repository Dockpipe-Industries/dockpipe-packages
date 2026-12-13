package appserversupervisor

import (
	"bufio"
	"encoding/json"
	"errors"
	"image"
	"strings"
	"testing"
)

func TestLargeNativeInputEcho(t *testing.T) {
	pngData := fixturePNG(t, image.NewGray(image.Rect(0, 0, 2, 2)))
	url := imageURL("png", paddedFixturePNG(pngData, maxInlineImageBytes))
	content := `[{"type":"text","text":"x` + strings.Repeat(`\u0001`, 190000) +
		`","text_elements":[]},{"type":"image","detail":null,"url":"` + url + `"}]`
	// Codex 0.144.1 repeats both inputs in each of these notifications.
	started := `{"method":"item/started","params":{"item":{"type":"userMessage","id":"i","clientId":null,"content":` +
		content + `},"threadId":"t","turnId":"u","startedAtMs":1234}}`
	completed := strings.ReplaceAll(started, "started", "completed")
	client := protocolClient{stableWire: true}
	if len(started) < maxFrameBytes || client.largeInputEcho([]byte(started)) {
		t.Fatal("large echo requires a corresponding input budget")
	}
	client.allowInputEcho("turn/start", len(content))
	client.allowInputEcho("turn/steer", 32)
	for _, notification := range []string{started, completed} {
		data := []byte(notification + "\n")
		split := client.frameSplitter()
		if _, _, err := split(data[:maxFrameBytes], false); err != nil {
			t.Fatal(err)
		}
		_, frame, err := split(data, false)
		if err != nil || !client.largeInputEcho(frame) {
			t.Fatal("native input echo was rejected")
		}
		var envelope rpcEnvelope
		if json.Unmarshal(frame, &envelope) != nil || !notificationShapeAllowed(*envelope.Method, envelope.Params) {
			t.Fatal("invalid native notification shape")
		}
	}

	for _, invalid := range []string{
		strings.Replace(started, "userMessage", "agentMessage", 1),
		strings.Replace(started, "item/started", "item/updated", 1),
		strings.Replace(started, "content", "other", 1),
		started + strings.Repeat(" ", echoMetadataBytes),
	} {
		if client.largeInputEcho([]byte(invalid)) {
			t.Fatal("allowed oversized non-echo payload")
		}
	}
	if _, _, err := client.frameSplitter()(make([]byte, client.echoLimit+1), false); !errors.Is(err, bufio.ErrTooLong) {
		t.Fatal("allowed unbounded input")
	}
}
