package appserversupervisor

import (
	"io"
)

// Child is the sole process instance owned by a Supervisor. Its streams remain
// private: CAS-03 only observes JSONL framing and never exposes or stores data.
type Child interface {
	Stdin() io.WriteCloser
	Stdout() io.ReadCloser
	Wait() error
	Kill() error
}
