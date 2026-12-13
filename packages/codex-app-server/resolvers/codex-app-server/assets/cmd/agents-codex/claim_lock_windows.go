package main

import (
	"os"
	"syscall"
	"unsafe"
)

var lockFileEx = syscall.NewLazyDLL("kernel32.dll").NewProc("LockFileEx")

func lockClaimFile(file *os.File) error {
	const failImmediately = 0x1
	const exclusiveLock = 0x2
	var offset syscall.Overlapped
	// Lock the first byte even when the file is empty. The lock is held for
	// this handle's lifetime and released by the OS when the process exits.
	result, _, err := lockFileEx.Call(file.Fd(), failImmediately|exclusiveLock, 0, 1, 0, uintptr(unsafe.Pointer(&offset)))
	if result == 0 {
		return err
	}
	return nil
}
