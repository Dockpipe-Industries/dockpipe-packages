package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

type idleClaim struct {
	Evidence  string `json:"evidence"`
	Model     string `json:"model"`
	Reasoning string `json:"reasoning"`
	ReadOnly  bool   `json:"read_only,omitempty"`
}

func sessionDirectory(requested, workspace string) (string, error) {
	if requested == "" {
		userDirectory, err := os.UserConfigDir()
		if err != nil {
			return "", err
		}
		requested = filepath.Join(userDirectory, "dockpipe", "codex-app-server")
	}
	if !filepath.IsAbs(requested) {
		return "", errors.New("state must have an absolute path outside the workspace")
	}
	if insideWorkspace(workspace, filepath.Clean(requested)) {
		return "", errors.New("state must be outside the workspace")
	}
	if err := os.MkdirAll(requested, 0o700); err != nil {
		return "", err
	}
	resolved, err := filepath.EvalSymlinks(requested)
	if err != nil {
		return "", err
	}
	if insideWorkspace(workspace, resolved) {
		return "", errors.New("state must be outside the workspace")
	}
	info, err := os.Stat(resolved)
	if err != nil || !info.IsDir() || (runtime.GOOS != "windows" && info.Mode().Perm()&0o022 != 0) {
		return "", errors.New("state must be in a directory writable only by its owner")
	}
	return resolved, nil
}

func insideWorkspace(workspace, path string) bool {
	relative, err := filepath.Rel(workspace, path)
	return err == nil && relative != ".." && !strings.HasPrefix(relative, ".."+string(filepath.Separator))
}

func randomRef() (string, error) {
	var value [24]byte
	if _, err := io.ReadFull(rand.Reader, value[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(value[:]), nil
}

func claimPath(root, workspace, thread string) string {
	key := sha256.Sum256([]byte(workspace + "\x00" + thread))
	return filepath.Join(root, hex.EncodeToString(key[:])+".idle")
}

// consumeIdle atomically claims and removes authorization to use a thread.
// An interrupted writer cannot leave an old idle claim available for replay.
func consumeIdle(path, privateRef string) (idleClaim, error) {
	claimed := path + "." + privateRef
	if err := os.Rename(path, claimed); err != nil {
		return idleClaim{}, err
	}
	defer os.Remove(claimed)
	file, err := os.Open(claimed)
	if err != nil {
		return idleClaim{}, err
	}
	defer file.Close()

	var claim idleClaim
	decoder := json.NewDecoder(io.LimitReader(file, 1024))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&claim); err != nil || !identifier.MatchString(claim.Model) || !identifier.MatchString(claim.Reasoning) || !identifier.MatchString(claim.Evidence) {
		return idleClaim{}, errors.New("idle claim is invalid")
	}
	if err := decoder.Decode(new(json.RawMessage)); !errors.Is(err, io.EOF) {
		return idleClaim{}, errors.New("idle claim is invalid")
	}
	return claim, nil
}

func publishIdle(path string, claim idleClaim) error {
	file, err := os.CreateTemp(filepath.Dir(path), ".idle-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	writeErr := json.NewEncoder(file).Encode(claim)
	if writeErr == nil {
		writeErr = file.Sync()
	}
	closeErr := file.Close()
	if writeErr != nil || closeErr != nil {
		return errors.Join(writeErr, closeErr)
	}
	return os.Rename(file.Name(), path)
}
