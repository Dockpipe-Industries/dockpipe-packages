package main

import (
	"context"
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

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type idleClaim struct {
	Evidence  string `json:"evidence"`
	Directory string `json:"directory,omitempty"`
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
	if err := appserversupervisor.MakeStoreDirectory(requested); err != nil {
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

type idleReservation struct {
	path     string
	held     string
	claim    idleClaim
	lock     *os.File
	consumed bool
}

// reserveIdle locks the thread without moving its durable claim. A process
// that exits during preflight releases the lock and leaves the claim usable.
func reserveIdle(path, privateRef string, request inputMessage) (*idleReservation, error) {
	lock, err := acquireClaimLock(path + ".lock")
	if err != nil {
		return nil, err
	}
	claim, err := readIdle(path)
	if err != nil || !claim.matches(request) {
		_ = lock.Close()
		return nil, errors.Join(errors.New("idle claim policy does not match"), err)
	}
	return &idleReservation{path: path, held: path + "." + privateRef, claim: claim, lock: lock}, nil
}

// consume runs at the transport's last pre-write boundary. Once the rename is
// durable, a crash must leave the old claim unavailable because a prompt may
// already have reached Codex. A returned error prevents the write entirely.
func (reservation *idleReservation) consume() error {
	if reservation == nil {
		return nil
	}
	if err := os.Rename(reservation.path, reservation.held); err != nil {
		return err
	}
	reservation.consumed = true
	return appserversupervisor.SyncDirectory(filepath.Dir(reservation.path))
}

func (claim idleClaim) matches(request inputMessage) bool {
	return (request.Model == "" || request.Model == claim.Model) &&
		(request.Reasoning == "" || request.Reasoning == claim.Reasoning) && request.ReadOnly == claim.ReadOnly
}

func (reservation *idleReservation) finish(restore bool) error {
	if reservation == nil {
		return nil
	}
	var err error
	if reservation.consumed {
		if restore {
			err = os.Rename(reservation.held, reservation.path)
		} else {
			err = os.Remove(reservation.held)
		}
		err = errors.Join(err, appserversupervisor.SyncDirectory(filepath.Dir(reservation.path)))
	}
	return errors.Join(err, reservation.lock.Close())
}

func readIdle(path string) (idleClaim, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return idleClaim{}, err
	}
	if !info.Mode().IsRegular() || info.Size() > 1024 || (runtime.GOOS != "windows" && info.Mode().Perm()&0o022 != 0) {
		return idleClaim{}, errors.New("idle claim is not a bounded private file")
	}
	file, err := os.Open(path)
	if err != nil {
		return idleClaim{}, err
	}
	defer file.Close()

	var claim idleClaim
	decoder := json.NewDecoder(io.LimitReader(file, 1025))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&claim); err != nil || !identifier.MatchString(claim.Model) ||
		!identifier.MatchString(claim.Reasoning) || !identifier.MatchString(claim.Evidence) || !validClaimDirectory(claim.Directory) {
		return idleClaim{}, errors.New("idle claim is invalid")
	}
	if err := decoder.Decode(new(json.RawMessage)); !errors.Is(err, io.EOF) {
		return idleClaim{}, errors.New("idle claim is invalid")
	}
	return claim, nil
}

func validClaimDirectory(directory string) bool {
	if directory == "" {
		return true
	}
	if len(directory) != 48 {
		return false
	}
	_, err := hex.DecodeString(directory)
	return err == nil
}

func evidenceDirectory(root, directory string) string {
	if directory == "" {
		return root
	}
	return filepath.Join(root, "attempts", directory)
}

func discardAttempt(root, directory string) {
	if directory != "" && validClaimDirectory(directory) {
		_ = os.RemoveAll(evidenceDirectory(root, directory))
	}
}

// stagedStore reads the previous claim's evidence only until the replacement
// supervisor saves a new document. Its writes cannot invalidate the old claim.
type stagedStore struct {
	current appserversupervisor.SnapshotStore
	prior   appserversupervisor.SnapshotStore
}

func (store stagedStore) Load(ctx context.Context, evidence string) ([]byte, error) {
	data, err := store.current.Load(ctx, evidence)
	if store.prior != nil && errors.Is(err, os.ErrNotExist) {
		return store.prior.Load(ctx, evidence)
	}
	return data, err
}

func (store stagedStore) Save(ctx context.Context, evidence string, data []byte) error {
	return store.current.Save(ctx, evidence, data)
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
	if err := os.Rename(file.Name(), path); err != nil {
		return err
	}
	return appserversupervisor.SyncDirectory(filepath.Dir(path))
}
