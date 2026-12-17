package main

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestImageSteerValidatesClosedFrame(t *testing.T) {
	valid := `{"op":"steer_images","text":"check","images":["reviewed"]}`
	for _, line := range []string{
		strings.Replace(valid, "check", " ", 1),
		strings.Replace(valid, "check", strings.Repeat("x", 4097), 1),
		strings.Replace(valid, "images", "Images", 1),
		strings.Replace(valid, "steer_images", "steer", 1),
		valid[:len(valid)-1] + `,"images":[]}`,
		valid[:len(valid)-1] + `,"thread":"other"}`,
		valid + strings.Repeat(" ", maxMultiImageRequestBytes),
	} {
		message, err := decodeMessage([]byte(line))
		if err == nil && message.validImageSteer([]byte(line)) {
			t.Fatal("malformed image steering frame accepted")
		}
	}
	message, err := decodeMessage([]byte(valid))
	if err != nil || !message.validImageSteer([]byte(valid)) {
		t.Fatal("valid envelope rejected")
	}
}

func TestBridgeSteersWithOrderedImagesOrRejectsWithoutTextFallback(t *testing.T) {
	for _, mode := range []string{"single", "ordered", "text-only", "invalid", "over-count"} {
		t.Run(mode, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			marker := filepath.Join(t.TempDir(), "steered")
			t.Setenv(fixtureImageMarker, marker)
			t.Setenv(fixtureImageModalities, "text,image")
			urls := []string{fixturePNGURL(t, 160, 112), fixturePNGURL(t, 164, 128)}
			switch mode {
			case "single":
				urls = urls[:1]
			case "text-only":
				t.Setenv(fixtureImageModalities, "text")
			case "invalid":
				urls[1] = "data:image/png;base64,AA=="
			case "over-count":
				urls = append(urls, urls[0], urls[0], urls[0])
			}
			var digests []string
			for _, url := range urls {
				digests = append(digests, fmt.Sprintf("%x", sha256.Sum256([]byte(url))))
			}
			t.Setenv(fixtureImageDigest, strings.Join(digests, ","))
			images, err := json.Marshal(urls)
			if err != nil {
				t.Fatal(err)
			}
			start := inputMessage{Version: 1, Operation: "start", Prompt: "image steer", StateDir: state, ReadOnly: true}
			messages := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
				if message.Type == "delta" {
					text := fixtureImagePrompt
					return &inputMessage{Operation: "steer_images", Text: &text, Images: images}, false
				}
				if message.Type == "tool" && strings.HasPrefix(message.Text, "Image steering rejected.") {
					return &inputMessage{Operation: "cancel"}, false
				}
				return nil, false
			})
			_, err = os.Stat(marker)
			if mode == "ordered" || mode == "single" {
				checkEvents(t, messages, "success", "thread", "delta", "usage", "done")
				if err != nil {
					t.Fatal("steering did not reach native turn")
				}
			} else {
				checkEvents(t, messages, "cancelled", "thread", "delta", "tool", "done")
				if !errors.Is(err, os.ErrNotExist) {
					t.Fatal("rejected instruction reached native turn")
				}
			}
			assertNoImageInState(t, state)
		})
	}
}

func TestBridgeCancelsWithoutWaitingForImageSteerReply(t *testing.T) {
	t.Setenv(fixtureImageModalities, "text,image")
	checkPendingSteer(t, "hold steer", "cancelled", map[string]any{
		"op": "steer_images", "text": "Inspect this", "images": []string{fixturePNGURL(t, 30, 30)},
	})
}

func TestRefusedImageSteerPreservesActiveTurnAndContinuation(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv(fixtureImageMarker, filepath.Join(t.TempDir(), "steered"))
	t.Setenv(fixtureImageModalities, "text,image")
	url := fixturePNGURL(t, 160, 112)
	t.Setenv(fixtureImageDigest, fmt.Sprintf("%x", sha256.Sum256([]byte(url))))
	images, err := json.Marshal([]string{url})
	if err != nil {
		t.Fatal(err)
	}
	start := inputMessage{
		Version: 1, Operation: "start", Prompt: "reject image steer",
		StateDir: state, ReadOnly: true, Reasoning: "low",
	}
	first := scriptedTurn(t, start, func(message outputMessage) (*inputMessage, bool) {
		switch message.Type {
		case "delta":
			text := fixtureImagePrompt
			return &inputMessage{Operation: "steer_images", Text: &text, Images: images}, false
		case "tool":
			text := "continue original"
			return &inputMessage{Operation: "steer", Text: &text}, false
		}
		return nil, false
	})
	checkEvents(t, first, "success", "thread", "delta", "tool", "usage", "done")
	if first[2].Text != "Image steering rejected. Codex declined the instruction." {
		t.Fatal("expected a sanitized refusal")
	}
	start.Thread = first[0].Thread
	start.Prompt = "resume with no deltas"
	resumed := scriptedTurn(t, start, func(outputMessage) (*inputMessage, bool) {
		return nil, false
	})
	checkEvents(t, resumed, "success", "thread", "delta", "usage", "done")
	assertNoImageInState(t, state)
}

func TestPendingImageSteerRejectsTextAndImageCorrections(t *testing.T) {
	_, state := fakeEnvironment(t)
	marker := filepath.Join(t.TempDir(), "steer-started")
	t.Setenv("AGENTS_CODEX_FIXTURE_STEER_MARKER", marker)
	t.Setenv(fixtureImageModalities, "text,image")
	images, err := json.Marshal([]string{fixturePNGURL(t, 30, 30)})
	if err != nil {
		t.Fatal(err)
	}
	start := inputMessage{Version: 1, Operation: "start", Prompt: "busy image steer", StateDir: state}
	instruction := "Inspect this"
	correction := "Use this correction instead"
	messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
		switch message.Type {
		case "delta":
			return []inputMessage{
				{Operation: "steer_images", Text: &instruction, Images: images},
				{Operation: "steer", Text: &correction},
				{Operation: "steer_images", Text: &correction, Images: images},
			}, false
		case "tool":
			if message.Text == "Image steering rejected. Another instruction is pending." {
				if err := waitForFixtureMarker(marker); err != nil {
					t.Fatal("original image steer did not reach the provider")
				}
				return []inputMessage{{Operation: "cancel"}}, false
			}
		}
		return nil, false
	})
	checkEvents(t, messages, "cancelled", "thread", "delta", "tool", "tool", "done")
	if messages[2].Text != "Text steering rejected. Another instruction is pending." {
		t.Fatal("missing busy notice for the text correction")
	}
}

func TestBridgeRejectsSteeringDuringProviderWaits(t *testing.T) {
	for _, prompt := range []string{"request approval", "request user input then stop"} {
		t.Run(prompt, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			t.Setenv(fixtureImageModalities, "text,image")
			images, err := json.Marshal([]string{fixturePNGURL(t, 30, 30)})
			if err != nil {
				t.Fatal(err)
			}
			start := inputMessage{Version: 1, Operation: "start", Prompt: prompt, StateDir: state}
			text := "private correction"
			var request string
			messages := scriptedTurnWithControls(t, start, func(message outputMessage) ([]inputMessage, bool) {
				if message.Type == "approval" || message.Type == "question" {
					request = message.ID
					return []inputMessage{
						{Operation: "steer_images", Text: &text, Images: images},
						{Operation: "steer", Text: &text},
					}, false
				}
				if message.Type == "tool" && message.Text == "Text steering rejected. The turn is not accepting instructions." {
					if prompt == "request approval" {
						allow := true
						return []inputMessage{{Operation: "decision", ID: request, Allow: &allow}}, false
					}
					return []inputMessage{{Operation: "cancel"}}, false
				}
				return nil, false
			})
			if prompt == "request approval" {
				messages = checkApprovedTool(t, messages, "Command execution")
				checkEvents(t, messages, "success", "thread", "tool", "approval", "tool", "tool", "decision_received", "done")
			} else {
				checkEvents(t, messages, "cancelled", "thread", "question", "tool", "tool", "done")
			}
			for i, message := range messages {
				if message.Type == "approval" || message.Type == "question" {
					if messages[i+1].Text != "Image steering rejected. The turn is not accepting instructions." {
						t.Fatal("missing explicit image refusal")
					}
				}
			}
		})
	}
}
