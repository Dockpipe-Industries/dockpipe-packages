package appserversupervisor

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"hash/crc32"
	"image"
	"image/jpeg"
	"image/png"
	"strings"
	"testing"
)

func TestParseInlineImageValidFormatsAndLimits(t *testing.T) {
	gray := image.NewGray(image.Rect(0, 0, 2, 2))
	pngData := fixturePNG(t, gray)
	var jpegData bytes.Buffer
	if err := jpeg.Encode(&jpegData, gray, nil); err != nil {
		t.Fatal(err)
	}

	for _, dataURL := range []string{
		imageURL("png", pngData),
		imageURL("jpeg", jpegData.Bytes()),
		imageURL("png", paddedFixturePNG(pngData, maxInlineImageBytes)),
		imageURL("png", fixturePNG(t, image.NewGray(image.Rect(0, 0, maxInlineImageDimension, 1)))),
		imageURL("png", fixturePNG(t, image.NewGray(image.Rect(0, 0, 1, maxInlineImageDimension)))),
	} {
		parsed, err := ParseInlineImage(dataURL)
		if err != nil || parsed.dataURL != dataURL {
			t.Fatalf("valid image URL did not round-trip: %v", err)
		}
	}
}

func TestParseInlineImageRejectsNonCanonicalOrInvalidData(t *testing.T) {
	pngData := fixturePNG(t, image.NewGray(image.Rect(0, 0, 2, 2)))
	validPNG := imageURL("png", pngData)
	header, content, _ := strings.Cut(validPNG, ",")
	tests := []struct {
		name    string
		dataURL string
	}{
		{name: "remote URL", dataURL: "https://example.invalid/image.png"},
		{name: "local path", dataURL: "/tmp/image.png"},
		{name: "other format", dataURL: imageURL("gif", pngData)},
		{name: "mismatched type", dataURL: imageURL("jpeg", pngData)},
		{name: "noncanonical selector", dataURL: strings.Replace(validPNG, "image/png", "IMAGE/PNG", 1)},
		{name: "embedded whitespace", dataURL: header + "," + content[:4] + "\n" + content[4:]},
		{name: "bad base64", dataURL: header + "," + content[:4] + "!" + content[4:]},
		{name: "only header and partial image data", dataURL: imageURL("png", pngData[:len(pngData)-20])},
		{name: "one decoded byte over limit", dataURL: imageURL("png", paddedFixturePNG(pngData, maxInlineImageBytes+1))},
		{name: "width over limit", dataURL: imageURL("png", fixturePNG(t, image.NewGray(image.Rect(0, 0, maxInlineImageDimension+1, 1))))},
		{name: "height over limit", dataURL: imageURL("png", fixturePNG(t, image.NewGray(image.Rect(0, 0, 1, maxInlineImageDimension+1))))},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			parsed, err := ParseInlineImage(test.dataURL)
			if !errors.Is(err, ErrInvalidInlineImage) || parsed.dataURL != "" {
				t.Fatalf("invalid image was accepted: %v", err)
			}
		})
	}
}

func imageURL(format string, data []byte) string {
	return "data:image/" + format + ";base64," + base64.StdEncoding.EncodeToString(data)
}

func fixturePNG(t *testing.T, bitmap image.Image) []byte {
	t.Helper()
	var data bytes.Buffer
	if err := png.Encode(&data, bitmap); err != nil {
		t.Fatal(err)
	}
	return data.Bytes()
}

// paddedFixturePNG adds valid ancillary text to a small PNG, so the test can
// vary compressed byte size without changing the pixel bounds.
func paddedFixturePNG(original []byte, size int) []byte {
	const chunkOverhead = 12
	chunk := make([]byte, size-len(original))
	binary.BigEndian.PutUint32(chunk, uint32(len(chunk)-chunkOverhead))
	copy(chunk[4:8], "tEXt")
	text := chunk[8 : len(chunk)-4]
	labelBytes := copy(text, "Fixture\x00")
	for index := labelBytes; index < len(text); index++ {
		text[index] = 'x'
	}
	binary.BigEndian.PutUint32(chunk[len(chunk)-4:], crc32.ChecksumIEEE(chunk[4:len(chunk)-4]))

	data := make([]byte, 0, size)
	end := len(original) - chunkOverhead
	data = append(data, original[:end]...)
	data = append(data, chunk...)
	data = append(data, original[end:]...)
	return data
}
