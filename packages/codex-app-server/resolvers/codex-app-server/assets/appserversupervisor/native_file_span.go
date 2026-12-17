package appserversupervisor

type nativeFileSpan struct {
	ByteRange   nativeTextRange `json:"byteRange"`
	Placeholder string          `json:"placeholder"`
}
