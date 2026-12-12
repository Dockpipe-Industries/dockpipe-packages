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
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	fixtureImagePrompt       = "Describe the fixture image."
	fixtureImageModalities   = "AGENTS_CODEX_FIXTURE_IMAGE_MODALITIES"
	fixtureImageDigest       = "AGENTS_CODEX_FIXTURE_IMAGE_DIGEST"
	fixtureImageMarker       = "AGENTS_CODEX_FIXTURE_IMAGE_MARKER"
	fixtureImageThreadMarker = "AGENTS_CODEX_FIXTURE_IMAGE_THREAD_MARKER"
)

type fixtureTurnInput struct {
	Name string `json:"name,omitempty"`
	Path string `json:"path,omitempty"`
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
	digests := strings.Split(os.Getenv(fixtureImageDigest), ",")
	if len(input) != 1+len(digests) || input[0] != (fixtureTurnInput{Type: "text", Text: fixtureImagePrompt}) {
		return errors.New("incorrect native image input")
	}
	for index, attachment := range input[1:] {
		digest := fmt.Sprintf("%x", sha256.Sum256([]byte(attachment.URL)))
		if attachment.Type != "image" || attachment.Text != "" || digest != digests[index] {
			return errors.New("incorrect native image attachment")
		}
	}
	return nil
}

func fixtureImage(t *testing.T) (string, json.RawMessage) {
	t.Helper()
	dataURL := fixturePNGURL(t, 320, 320)
	raw, err := json.Marshal(dataURL)
	if err != nil {
		t.Fatal(err)
	}
	return dataURL, raw
}

func fixturePNGURL(t *testing.T, width, height int) string {
	t.Helper()
	var buffer bytes.Buffer
	encoder := png.Encoder{CompressionLevel: png.NoCompression}
	// An early native userMessage echo is larger than the replay buffer's
	// ordinary payload budget, without exceeding the image attachment limit.
	bitmap := image.NewRGBA(image.Rect(0, 0, width, height))
	if err := encoder.Encode(&buffer, bitmap); err != nil {
		t.Fatal(err)
	}
	return "data:image/png;base64," + base64.StdEncoding.EncodeToString(buffer.Bytes())
}

func TestBridgeRejectsUnsupportedImagesBeforeCreatingNativeThread(t *testing.T) {
	singleURL := fixturePNGURL(t, 2, 2)
	secondURL := fixturePNGURL(t, 3, 2)
	single, err := json.Marshal(singleURL)
	if err != nil {
		t.Fatal(err)
	}
	multiple, err := json.Marshal([]string{singleURL, secondURL})
	if err != nil {
		t.Fatal(err)
	}
	tests := []struct {
		name    string
		request inputMessage
		digests string
	}{
		{
			name:    "single image",
			request: inputMessage{Image: single},
			digests: fmt.Sprintf("%x", sha256.Sum256([]byte(singleURL))),
		},
		{
			name:    "multiple images",
			request: inputMessage{Images: multiple},
			digests: fmt.Sprintf("%x,%x", sha256.Sum256([]byte(singleURL)), sha256.Sum256([]byte(secondURL))),
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			_, state := fakeEnvironment(t)
			marker := filepath.Join(t.TempDir(), "native-thread-started")
			t.Setenv(fixtureImageThreadMarker, marker)
			t.Setenv(fixtureImageDigest, test.digests)
			t.Setenv(fixtureImageModalities, "text")
			request := test.request
			request.Version = 1
			request.Operation = "start"
			request.Prompt = fixtureImagePrompt
			request.StateDir = state
			noControl := func(outputMessage) (*inputMessage, bool) { return nil, false }

			rejected := scriptedTurn(t, request, noControl)
			checkEvents(t, rejected, "failure", "done")
			if !strings.Contains(rejected[0].Text, "has not advertised image input") {
				t.Fatalf("image model preflight lacked its failure message: %+v", rejected)
			}
			if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("rejected image triggered native thread/start: %v", err)
			}

			t.Setenv(fixtureImageModalities, "text,image")
			accepted := scriptedTurn(t, request, noControl)
			checkEvents(t, accepted, "success", "thread", "delta", "done")
			if _, err := os.Stat(marker); err != nil {
				t.Fatalf("accepted image did not create a native thread: %v", err)
			}
		})
	}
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
	assertNoImageInState(t, state)
}

func assertNoImageInState(t *testing.T, state string) {
	t.Helper()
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

func TestBridgeDispatchesMultipleImagesInOrderAndEnforcesWireLimit(t *testing.T) {
	_, state := fakeEnvironment(t)
	t.Setenv(fixtureImageModalities, "text,image")
	dataURLs := []string{fixturePNGURL(t, 160, 320), fixturePNGURL(t, 161, 320)}
	rawImages, err := json.Marshal(dataURLs)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(fixtureImageDigest, fmt.Sprintf("%x,%x", sha256.Sum256([]byte(dataURLs[0])), sha256.Sum256([]byte(dataURLs[1]))))

	request := inputMessage{Version: 1, Operation: "start", Prompt: fixtureImagePrompt, Images: rawImages, StateDir: state}
	over := runPaddedImageRequest(t, request, maxMultiImageRequestBytes+1)
	checkEvents(t, over, "failure", "done")
	if !strings.Contains(over[0].Text, "exceeds 1 MiB") {
		t.Fatalf("oversized request lacked its limit error: %+v", over)
	}
	if _, err := os.Stat(state); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("oversized image request opened continuation state: %v", err)
	}

	initial := runPaddedImageRequest(t, request, maxMultiImageRequestBytes)
	checkEvents(t, initial, "success", "thread", "delta", "done")
	if initial[1].Text != "image received" || initial[2].Text != "" {
		t.Fatalf("multiple images did not leave a clean continuation: %+v", initial)
	}
	assertNoImageInState(t, state)

	request.Thread = initial[0].Thread
	marker := filepath.Join(t.TempDir(), "images-dispatched")
	t.Setenv(fixtureImageMarker, marker)
	t.Setenv(fixtureImageModalities, "text")
	rejected := runPaddedImageRequest(t, request, maxMultiImageRequestBytes)
	checkEvents(t, rejected, "failure", "thread", "done")
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("model policy rejection did not prevent dispatch: %v", err)
	}

	t.Setenv(fixtureImageModalities, "text,image")
	resumed := runPaddedImageRequest(t, request, maxMultiImageRequestBytes)
	checkEvents(t, resumed, "success", "thread", "delta", "done")
	if resumed[0].Thread != request.Thread || resumed[2].Text != "" {
		t.Fatalf("model policy rejection consumed the continuation: %+v", resumed)
	}
}

func TestBridgePreservesSingleImageRequestOverOneMiB(t *testing.T) {
	_, state := fakeEnvironment(t)
	dataURL, rawImage := fixtureImage(t)
	t.Setenv(fixtureImageDigest, fmt.Sprintf("%x", sha256.Sum256([]byte(dataURL))))
	t.Setenv(fixtureImageModalities, "text,image")

	request := inputMessage{Version: 1, Operation: "start", Prompt: fixtureImagePrompt, Image: rawImage, StateDir: state}
	messages := runPaddedImageRequest(t, request, maxMultiImageRequestBytes+1)
	checkEvents(t, messages, "success", "thread", "delta", "done")
}

func runPaddedImageRequest(t *testing.T, request inputMessage, frameBytes int) []outputMessage {
	t.Helper()
	raw, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	const ending = "\r\n"
	raw = append(raw, bytes.Repeat([]byte(" "), frameBytes-len(raw)-len(ending))...)
	raw = append(raw, ending...)
	return scriptedTurnWithInput(t, func(writer io.Writer) error {
		_, err := writer.Write(raw)
		return err
	}, func(outputMessage) ([]inputMessage, bool) {
		return nil, false
	})
}

func TestBridgeRejectsUnsupportedImageRequestShapesBeforeOpeningState(t *testing.T) {
	_, state := fakeEnvironment(t)
	tests := []inputMessage{
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`null`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`["data:image/png;base64,invalid"]`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`"https://example.invalid/test.png"`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`"data:image/png;base64,invalid"`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`null`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`[]`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`["data:image/png;base64,invalid"]`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`["invalid",null]`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`["invalid",8]`)},
		{Operation: "start", Prompt: "fixture", Images: json.RawMessage(`["a","b","c","d","e"]`)},
		{Operation: "start", Prompt: "fixture", Image: json.RawMessage(`null`), Images: json.RawMessage(`["invalid","invalid"]`)},
		{Operation: "inspect", Section: "models", Image: json.RawMessage(`null`)},
		{Operation: "inspect", Section: "models", Images: json.RawMessage(`null`)},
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
			{Operation: "cancel", Images: json.RawMessage(`["invalid","invalid"]`)},
			{Operation: "cancel", TerminalOutput: true},
			{Operation: "steer", Text: &steer},
		}, false
	})
	checkEvents(t, messages, "success", "thread", "tool", "tool", "delta", "usage", "done")
}
