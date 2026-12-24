package main

import (
	"sync"
	"sync/atomic"
)

type outputStream struct {
	mutex         sync.Mutex
	queue         chan outputMessage
	drained       chan struct{}
	stalled       chan struct{}
	stop          func()
	streamed      bool
	terminalBytes int
	closed        bool
	failed        atomic.Bool
}
