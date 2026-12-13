package appserversupervisor

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
)

const (
	inspectionHistoryCursorVersion = 1
	inspectionHistoryScopeEnd      = 1 + sha256.Size
	inspectionHistoryDigestEnd     = inspectionHistoryScopeEnd + sha256.Size
	inspectionHistoryCursorBytes   = inspectionHistoryDigestEnd + 4
)

// inspectionHistoryCursor records the exclusive end of the next earlier page
// and binds it to the exact native turns payload.
type inspectionHistoryCursor struct {
	digest [sha256.Size]byte
	end    int
}

func decodeInspectionHistoryCursor(value, workspace, threadID, search string) (inspectionHistoryCursor, error) {
	if len(value) != base64.RawURLEncoding.EncodedLen(inspectionHistoryCursorBytes) {
		return inspectionHistoryCursor{}, ErrInspectionCursor
	}
	data, err := base64.RawURLEncoding.Strict().DecodeString(value)
	if err != nil || len(data) != inspectionHistoryCursorBytes || data[0] != inspectionHistoryCursorVersion {
		return inspectionHistoryCursor{}, ErrInspectionCursor
	}
	scope := inspectionHistoryScope(workspace, threadID, search)
	end := binary.BigEndian.Uint32(data[inspectionHistoryDigestEnd:])
	if !bytes.Equal(data[1:inspectionHistoryScopeEnd], scope[:]) || end == 0 || end > maxFrameBytes {
		return inspectionHistoryCursor{}, ErrInspectionCursor
	}
	cursor := inspectionHistoryCursor{end: int(end)}
	copy(cursor.digest[:], data[inspectionHistoryScopeEnd:inspectionHistoryDigestEnd])
	return cursor, nil
}

func encodeInspectionHistoryCursor(workspace, threadID, search string, digest [sha256.Size]byte, end int) string {
	var data [inspectionHistoryCursorBytes]byte
	data[0] = inspectionHistoryCursorVersion
	scope := inspectionHistoryScope(workspace, threadID, search)
	copy(data[1:inspectionHistoryScopeEnd], scope[:])
	copy(data[inspectionHistoryScopeEnd:inspectionHistoryDigestEnd], digest[:])
	binary.BigEndian.PutUint32(data[inspectionHistoryDigestEnd:], uint32(end))
	return base64.RawURLEncoding.EncodeToString(data[:])
}

func inspectionHistoryScope(workspace, threadID, search string) [sha256.Size]byte {
	scope := workspace + "\x00" + threadID
	if search != "" {
		scope += "\x00" + search
	}
	return sha256.Sum256([]byte(scope))
}
