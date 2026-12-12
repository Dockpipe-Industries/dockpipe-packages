package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/png"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	fixtureImagePrompt     = "Describe the fixture image."
	fixtureImageModalities = "AGENTS_CODEX_FIXTURE_IMAGE_MODALITIES"
	fixtureImageDigest     = "AGENTS_CODEX_FIXTURE_IMAGE_DIGEST"
	fixtureImageMarker     = "AGENTS_CODEX_FIXTURE_IMAGE_MARKER"
)

type fixtureTurnInput struct {
	Type string `json:"type"`
	Text string `json:"text,omitempty"`
	URL  string `json:"url,omitempty"`
}

func verifyFixtureImageInput(input []fixtureTurnInput) error {
	if marker := os.Getenv(fixtureImageMarker); marker != "" {
		if err := os.WriteFile(marker, nil, 0o600); err != nil {
			return err
		}
	}
	if len(input) != 2 || input[0] != (fixtureTurnInput{Type: "text", Text: fixtureImagePrompt}) ||
		input[1].Type != "image" || input[1].Text != "" ||
		fmt.Sprintf("%x", sha256.Sum256([]byte(input[1].URL))) != os.Getenv(fixtureImageDigest) {
		return errors.New("incorrect native image input")
	}
	return nil
}

func fixtureImage(t *testing.T) (string, json.RawMessage) {
	t.Helper()
	var buffer bytes.Buffer
	encoder := png.Encoder{CompressionLevel: png.NoCompression}
	// An early native userMessage echo is larger than the replay buffer's
	// ordinary payload budget, without exceeding the image attachment limit.
	bitmap := image.NewRGBA(image.Rect(0, 0, 320, 320))
	if err := encoder.Encode(&buffer, bitmap); err != nil {
		t.Fatal(err)
	}
	dataURL := "data:image/png;base64," + base64.StdEncoding.EncodeToString(buffer.Bytes())
	raw, err := json.Marshal(dataURL)
	if err != nil {
		t.Fatal(err)
	}
	return dataURL, raw
}

func TestBridgeDispatchesAnInlineImageAndRechecksTheResumedModel(t *testing.T) {
	_, state := fakeEnvironment(t)
	dataURL, rawImage := fixtureImage(t)
	t.Setenv(fixtureImageDigest, fmt.Sprintf("%x", sha256.Sum256([]byte(dataURL))))
	t.Setenv(fixtureImageModalities, "text,image")
	request := inputMessage{Version: 1, Operation: "start", Prompt: fixtureImagePrompt, Image: rawImage, StateDir: state}
	noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }
	initial := scriptedTurn(t, request, noControl)
	checkEvents(t, initial, "success", "thread", "delta", "done")
	if initial[1].Text != "image received" || initial[2].Text != "" {
		t.Fatalf("image input did not leave a clean idle continuation: %+v", initial)
	}

	request.Thread = initial[0].Thread
	marker := filepath.Join(t.TempDir(), "image-dispatched")
	t.Setenv(fixtureImageMarker, marker)
	for _, modalities := range []string{"text", ""} {
		t.Setenv(fixtureImageModalities, modalities)
		rejected := scriptedTurn(t, request, noControl)
		checkEvents(t, rejected, "failure", "thread", "done")
		if !strings.Contains(rejected[1].Text, "has not advertised image input") {
			t.Fatalf("unsupported model did not reject the image: %+v", rejected)
		}
		if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("a rejected image reached turn/start: %v", err)
		}
	}

	t.Setenv(fixtureImageModalities, "text,image")
	resumed := scriptedTurn(t, request, noControl)
	checkEvents(t, resumed, "success", "thread", "delta", "done")
	if resumed[0].Thread != request.Thread || resumed[2].Text != "" {
		t.Fatalf("a rejected image consumed the original continuation: %+v", resumed)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("valid attachment did not reach turn/start: %v", err)
	}
	if err := filepath.WalkDir(state, func(path string, entry fs.DirEntry, readErr error) error {
		if readErr != nil || entry.IsDir() {
			return readErr
		}
		data, err := os.ReadFile(path)
		if err == nil && bytes.Contains(data, []byte("data:image/")) {
			return errors.New("inline attachment escaped into bridge state")
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func TestBridgeRejectsUnsupportedImageRequestShapesBeforeOpeningState(t *testing.T) {
	_, state := fakeEnvironment(t)
	tests := []inputMessage{
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`null`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`["data:image/png;base64,invalid"]`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`"https://example.invalid/test.png"`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`"data:image/png;base64,invalid"`)},
		{Operation: "inspect", Section: "models", Image: json.RawMessage(`null`)},
		{Operation: "inspect", Section: "models", TerminalOutput: true},
	}
	for _, request := range tests {
		request.Version, request.StateDir = 1, state
		messages := scriptedTurn(t, request, func(outputMessage) (*inputMessage, bool) { return nil, false })
		checkEvents(t, messages, "failure", "done")
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("invalid image request opened continuation state: %v", err)
	}
}

func TestBridgeIgnoresAnImageSentOnControl(t *testing.T) {
	_, state := fakeEnvironment(t)
	request := inputMessage{Version: 1, Operation: "start", Prompt: "stream and steer", Reasoning: "low", StateDir: state}
	messages := scriptedTurnWithControls(t, request, func(message outputMessage) ([]inputMessage, bool) {
		if message.Type != "delta" {
			return nil, false
		}
		steer := "Continue the fixture."
		return []inputMessage{
			{Operation: "cancel", Image: json.RawMessage(`"data:image/png;base64,invalid"`)},
			{Operation: "cancel", TerminalOutput: true},
			{Operation: "steer", Text: &steer},
		}, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "usage", "done")
}
