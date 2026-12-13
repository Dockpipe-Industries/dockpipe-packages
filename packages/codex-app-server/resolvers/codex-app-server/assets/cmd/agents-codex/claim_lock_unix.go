//go:build linux || darwin

package main

import (
	"os"
	"syscall"
)

func lockClaimFile(file *os.File) error {
	return syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
}
