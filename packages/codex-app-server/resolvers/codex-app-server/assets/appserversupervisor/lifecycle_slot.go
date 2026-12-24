package appserversupervisor

import (
	"sync"
)

type lifecycleSlot struct {
	once sync.Once
	held chan struct{}
}
