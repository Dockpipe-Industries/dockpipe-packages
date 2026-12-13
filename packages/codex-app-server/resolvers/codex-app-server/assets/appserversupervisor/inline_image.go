package appserversupervisor

import (
	"bytes"
	"encoding/base64"
	"errors"
	"image"
	_ "image/jpeg"
	_ "image/png"
	"strings"
)

const (
	maxInlineImageBytes     = 512 * 1024
	maxInlineImageDimension = 4096
	maxInlineImagePixels    = 16_777_216
	maxInlineImageCount     = 4
	maxInlineImageBase64    = 4 * ((maxInlineImageBytes + 2) / 3)
	maxInlineImagesBase64   = maxInlineImageBase64 + 12
)

var (
	ErrInvalidInlineImage    = errors.New("invalid Codex inline image")
	ErrImageModelUnsupported = errors.New("the selected Codex model has not advertised text and image input")
)

// InlineImage holds a verified PNG or JPEG data URL for one prompt dispatch.
// The zero value omits the image.
type InlineImage struct {
	dataURL string
}

// InlineImages holds a validated, ordered set of PNG or JPEG attachments.
// The zero value omits attachments.
type InlineImages struct {
	dataURLs []string
}

type inlineImageData struct {
	bytes  []byte
	width  int
	height int
}

// ParseInlineImage accepts a single canonical PNG or JPEG data URL. It checks
// the byte and pixel bounds before decoding image content.
func ParseInlineImage(dataURL string) (InlineImage, error) {
	images, err := ParseInlineImages([]string{dataURL})
	if err != nil {
		return InlineImage{}, err
	}
	return InlineImage{dataURL: images.dataURLs[0]}, nil
}

// ParseInlineImages validates one to four canonical PNG or JPEG data URLs
// within the combined byte and pixel budgets before allowing prompt dispatch.
func ParseInlineImages(dataURLs []string) (InlineImages, error) {
	if len(dataURLs) == 0 || len(dataURLs) > maxInlineImageCount {
		return InlineImages{}, ErrInvalidInlineImage
	}
	var base64Bytes int
	for _, dataURL := range dataURLs {
		_, content, found := strings.Cut(dataURL, ",")
		if !found || len(content) == 0 || len(content) > maxInlineImagesBase64-base64Bytes {
			return InlineImages{}, ErrInvalidInlineImage
		}
		base64Bytes += len(content)
	}

	var decoded [maxInlineImageCount]inlineImageData
	var decodedBytes, pixels int
	for index, dataURL := range dataURLs {
		data, err := decodeInlineImageConfig(dataURL)
		if err != nil {
			return InlineImages{}, err
		}
		decodedBytes += len(data.bytes)
		pixels += data.width * data.height
		if decodedBytes > maxInlineImageBytes || pixels > maxInlineImagePixels {
			return InlineImages{}, ErrInvalidInlineImage
		}
		decoded[index] = data
	}
	for _, data := range decoded[:len(dataURLs)] {
		bitmap, _, err := image.Decode(bytes.NewReader(data.bytes))
		if err != nil || bitmap.Bounds().Dx() != data.width || bitmap.Bounds().Dy() != data.height {
			return InlineImages{}, ErrInvalidInlineImage
		}
	}
	return InlineImages{dataURLs: append([]string(nil), dataURLs...)}, nil
}

func decodeInlineImageConfig(dataURL string) (inlineImageData, error) {
	header, content, found := strings.Cut(dataURL, ",")
	if !found || len(content) == 0 || len(content) > maxInlineImageBase64 {
		return inlineImageData{}, ErrInvalidInlineImage
	}
	var format string
	switch header {
	case "data:image/png;base64":
		format = "png"
	case "data:image/jpeg;base64":
		format = "jpeg"
	default:
		return inlineImageData{}, ErrInvalidInlineImage
	}

	data, err := base64.StdEncoding.Strict().DecodeString(content)
	if err != nil || len(data) > maxInlineImageBytes || base64.StdEncoding.EncodeToString(data) != content {
		return inlineImageData{}, ErrInvalidInlineImage
	}
	config, detected, err := image.DecodeConfig(bytes.NewReader(data))
	if err != nil || detected != format || config.Width < 1 || config.Height < 1 ||
		config.Width > maxInlineImageDimension || config.Height > maxInlineImageDimension {
		return inlineImageData{}, ErrInvalidInlineImage
	}
	return inlineImageData{bytes: data, width: config.Width, height: config.Height}, nil
}
