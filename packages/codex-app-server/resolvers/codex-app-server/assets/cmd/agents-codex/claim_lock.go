package main

import (
	"errors"
	"os"
	"runtime"
)

// acquireClaimLock uses a stable lock inode. Removing it would let a second
// process lock a different inode before the current owner releases its lock.
func acquireClaimLock(path string) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_EXCL, 0o600)
	if errors.Is(err, os.ErrExist) {
		file, err = openExistingClaimLock(path)
	}
	if err != nil {
		return nil, err
	}
	if err := lockClaimFile(file); err != nil {
		_ = file.Close()
		return nil, err
	}
	return file, nil
}

func openExistingClaimLock(path string) (*os.File, error) {
	before, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !validClaimLockInfo(before) {
		return nil, errors.New("continuation lock must be a private regular file")
	}
	file, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		return nil, err
	}
	opened, statErr := file.Stat()
	after, pathErr := os.Lstat(path)
	if statErr != nil || pathErr != nil || !validClaimLockInfo(after) ||
		!os.SameFile(before, opened) || !os.SameFile(after, opened) {
		_ = file.Close()
		return nil, errors.New("continuation lock changed while opening")
	}
	return file, nil
}

func validClaimLockInfo(info os.FileInfo) bool {
	return info.Mode().IsRegular() && (runtime.GOOS == "windows" || info.Mode().Perm()&0o022 == 0)
}
