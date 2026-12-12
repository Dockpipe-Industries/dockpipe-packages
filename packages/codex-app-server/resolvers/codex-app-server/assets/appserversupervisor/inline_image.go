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

// ParseInlineImage accepts a single canonical PNG or JPEG data URL. It checks
// the byte and pixel bounds before decoding image content.
func ParseInlineImage(dataURL string) (InlineImage, error) {
	header, content, found := strings.Cut(dataURL, ",")
	if !found || len(content) == 0 || len(content) > base64.StdEncoding.EncodedLen(maxInlineImageBytes) {
		return InlineImage{}, ErrInvalidInlineImage
	}
	var format string
	switch header {
	case "data:image/png;base64":
		format = "png"
	case "data:image/jpeg;base64":
		format = "jpeg"
	default:
		return InlineImage{}, ErrInvalidInlineImage
	}

	data, err := base64.StdEncoding.Strict().DecodeString(content)
	if err != nil || len(data) > maxInlineImageBytes || base64.StdEncoding.EncodeToString(data) != content {
		return InlineImage{}, ErrInvalidInlineImage
	}
	config, detected, err := image.DecodeConfig(bytes.NewReader(data))
	if err != nil || detected != format || config.Width < 1 || config.Height < 1 ||
		config.Width > maxInlineImageDimension || config.Height > maxInlineImageDimension {
		return InlineImage{}, ErrInvalidInlineImage
	}
	reader := bytes.NewReader(data)
	decoded, _, err := image.Decode(reader)
	if err != nil || decoded.Bounds().Dx() != config.Width || decoded.Bounds().Dy() != config.Height {
		return InlineImage{}, ErrInvalidInlineImage
	}
	return InlineImage{dataURL: dataURL}, nil
}
