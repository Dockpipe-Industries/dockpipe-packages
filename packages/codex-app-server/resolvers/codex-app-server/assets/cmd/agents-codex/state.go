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
	"slices"
	"strings"
	"sync"

	"dockpipe.packages/codex-app-server/appserversupervisor"
)

type idleClaim struct {
	Evidence    string `json:"evidence"`
	Directory   string `json:"directory,omitempty"`
	Model       string `json:"model"`
	Reasoning   string `json:"reasoning"`
	ReadOnly    bool   `json:"read_only,omitempty"`
	ThreadKey   string `json:"thread_key,omitempty"`
	Predecessor string `json:"predecessor,omitempty"`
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
	requested = filepath.Clean(requested)
	if insideWorkspace(workspace, requested) {
		return "", errors.New("state must be outside the workspace")
	}
	candidate, err := stateDirectoryCandidate(requested)
	if err != nil {
		return "", err
	}
	if insideWorkspace(workspace, candidate) {
		return "", errors.New("state must be outside the workspace")
	}
	if err := appserversupervisor.MakeStoreDirectory(candidate); err != nil {
		return "", err
	}
	resolved, err := filepath.EvalSymlinks(candidate)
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

// stateDirectoryCandidate resolves the nearest existing parent before any
// directory is created, including symlinked parents of a missing leaf.
func stateDirectoryCandidate(path string) (string, error) {
	var missing []string
	for {
		_, err := os.Lstat(path)
		if err == nil {
			resolved, err := filepath.EvalSymlinks(path)
			if err != nil {
				return "", err
			}
			info, err := os.Stat(resolved)
			if err != nil || !info.IsDir() {
				return "", errors.Join(errors.New("state parent must be a directory"), err)
			}
			slices.Reverse(missing)
			return filepath.Join(append([]string{resolved}, missing...)...), nil
		}
		parent := filepath.Dir(path)
		if !errors.Is(err, os.ErrNotExist) || parent == path {
			return "", err
		}
		missing = append(missing, filepath.Base(path))
		path = parent
	}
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
	path          string
	prepared      string
	held          string
	claim         idleClaim
	lock          *os.File
	phase         idleClaimPhase
	syncDirectory func(string) error
}

type idleClaimPhase uint8

const (
	claimPublished idleClaimPhase = iota
	claimPrepared
	claimStaged
	claimConsumed
)

// dispatchClaim keeps the thread lock alive until pending filesystem operations
// finish and prevents a callback from starting after finalization begins.
type dispatchClaim struct {
	mutex         sync.Mutex
	closed        bool
	commitStarted bool
	done          <-chan struct{}
}

func (claim *dispatchClaim) start(commit bool) (func(), bool) {
	claim.mutex.Lock()
	defer claim.mutex.Unlock()
	if claim.closed {
		return nil, false
	}
	done := make(chan struct{})
	claim.done = done
	claim.commitStarted = commit
	return func() { close(done) }, true
}

func (claim *dispatchClaim) prepare(ctx context.Context, reservation *idleReservation) error {
	complete, started := claim.start(false)
	if !started {
		return context.Canceled
	}
	result := make(chan error, 1)
	go func() {
		err := ctx.Err()
		if err == nil {
			err = reservation.prepare()
		}
		complete()
		result <- err
	}()
	select {
	case err := <-result:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

// seal prevents a delayed callback from beginning after the transport returns.
func (claim *dispatchClaim) seal() (commitStarted bool, done <-chan struct{}) {
	claim.mutex.Lock()
	defer claim.mutex.Unlock()
	claim.closed = true
	return claim.commitStarted, claim.done
}

func (claim *dispatchClaim) finish(ctx context.Context, cleanup func() error) (error, bool) {
	var done <-chan struct{}
	if claim != nil {
		_, done = claim.seal()
	}
	result := make(chan error, 1)
	go func() {
		if done != nil {
			<-done
		}
		result <- cleanup()
	}()
	select {
	case err := <-result:
		return err, true
	case <-ctx.Done():
		// The worker retains the reservation lock until its filesystem
		// operations settle or the process exits.
		return nil, false
	}
}

// reserveIdle accepts one published, prepared, or verified successor claim.
// Every reservation still requires downstream native idle verification.
func reserveIdle(path, privateRef string, request inputMessage) (*idleReservation, error) {
	lock, err := acquireClaimLock(path + ".lock")
	if err != nil {
		return nil, err
	}
	reservation, err := reserveLockedIdle(path, privateRef, request, lock)
	if err != nil {
		_ = lock.Close()
	}
	return reservation, err
}

func reserveLockedIdle(path, privateRef string, request inputMessage, lock *os.File) (*idleReservation, error) {
	claim, phase, err := locateIdle(path)
	if err != nil || !claim.matches(request) {
		return nil, errors.Join(errors.New("idle claim policy does not match"), err)
	}
	if phase == claimStaged {
		if _, err := readClaimPredecessor(path, claim); err != nil {
			return nil, err
		}
		if err := promoteSuccessor(path, appserversupervisor.SyncDirectory); err != nil {
			return nil, err
		}
		phase = claimPublished
	} else if claim.Predecessor != "" {
		// A previous owner's promotion may have stopped before syncing the
		// published name. The predecessor must survive until that sync succeeds.
		if err := appserversupervisor.SyncDirectory(filepath.Dir(path)); err != nil {
			return nil, err
		}
	}
	if err := retireClaimPredecessor(path, claim, appserversupervisor.SyncDirectory); err != nil {
		return nil, err
	}
	return &idleReservation{
		path: path, prepared: path + ".prepared", held: path + "." + privateRef, claim: claim, lock: lock,
		phase: phase, syncDirectory: appserversupervisor.SyncDirectory,
	}, nil
}

// locateIdle never chooses between conflicting candidates or falls back from
// a malformed candidate. A staged successor has its own workspace/thread key.
func locateIdle(path string) (idleClaim, idleClaimPhase, error) {
	candidates := []struct {
		path  string
		phase idleClaimPhase
	}{
		{path: path, phase: claimPublished},
		{path: path + ".prepared", phase: claimPrepared},
		{path: path + ".successor", phase: claimStaged},
	}
	var claim idleClaim
	var phase idleClaimPhase
	found := false
	for _, candidate := range candidates {
		current, err := readIdle(candidate.path)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return idleClaim{}, 0, err
		}
		if found ||
			(current.ThreadKey != "" && current.ThreadKey != filepath.Base(path)) ||
			(candidate.phase == claimStaged && current.Predecessor == "") {
			return idleClaim{}, 0, errors.New("ambiguous idle claim")
		}
		claim, phase, found = current, candidate.phase, true
	}
	if !found {
		return idleClaim{}, 0, os.ErrNotExist
	}
	return claim, phase, nil
}

// prepare moves the claim into a recoverable namespace before turn/start is
// attempted. An aborted or interrupted sync leaves either name recoverable.
func (reservation *idleReservation) prepare() error {
	if reservation.phase == claimPublished {
		if err := os.Rename(reservation.path, reservation.prepared); err != nil {
			return err
		}
		reservation.phase = claimPrepared
	}
	return reservation.syncDirectory(filepath.Dir(reservation.path))
}

// consume runs at the transport's last pre-write boundary. Once the rename is
// durable, a crash must leave the old claim unavailable because a prompt may
// already have reached Codex. A returned error prevents the write entirely.
func (reservation *idleReservation) consume() error {
	if reservation == nil {
		return nil
	}
	if reservation.phase != claimPrepared {
		return errors.New("idle claim is not prepared")
	}
	if err := os.Rename(reservation.prepared, reservation.held); err != nil {
		return err
	}
	reservation.phase = claimConsumed
	return reservation.syncDirectory(filepath.Dir(reservation.path))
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
	if reservation.phase == claimConsumed {
		if restore {
			err = os.Rename(reservation.held, reservation.prepared)
		} else {
			err = os.Remove(reservation.held)
		}
		err = errors.Join(err, reservation.syncDirectory(filepath.Dir(reservation.path)))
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
		!identifier.MatchString(claim.Reasoning) || !identifier.MatchString(claim.Evidence) || !validClaimDirectory(claim.Directory) ||
		(claim.ThreadKey != "" && !identifier.MatchString(claim.ThreadKey)) ||
		(claim.Predecessor != "" && (claim.ThreadKey == "" || claim.Directory == "" || !validClaimDigest(claim.Predecessor))) {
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

var errPredecessorCleanup = errors.New("published continuation has pending predecessor cleanup")

// publishSuccessor starts only after verified idle evidence and a confirmed
// clean shutdown. It keeps the exact consumed claim until the verified stage
// was durably promoted, so a later owner can finish an interrupted publication.
func publishSuccessor(path string, claim idleClaim, reservation *idleReservation) (bool, error) {
	return publishSuccessorPrepared(path, claim, reservation, nil)
}

// publishSuccessorPrepared can persist a fork receipt before promotion. The
// ordinary publisher and its post-publication cleanup semantics stay unchanged.
func publishSuccessorPrepared(path string, claim idleClaim, reservation *idleReservation, prepare func(idleClaim) error) (bool, error) {
	syncDirectory := appserversupervisor.SyncDirectory
	if reservation == nil {
		lock, err := acquireClaimLock(path + ".lock")
		if err != nil {
			return false, err
		}
		defer lock.Close()
	} else {
		syncDirectory = reservation.syncDirectory
	}
	successor, staged, err := stageSuccessor(path, claim, reservation)
	if err != nil {
		return staged, err
	}
	if prepare != nil {
		if err := prepare(successor); err != nil {
			return staged, err
		}
	}
	if err := promoteSuccessor(path, syncDirectory); err != nil {
		return true, err
	}
	if err := retireClaimPredecessor(path, successor, syncDirectory); err != nil {
		return true, errors.Join(errPredecessorCleanup, err)
	}
	return true, nil
}

// stageSuccessor puts exact predecessor evidence beside the new claim. For a
// fresh thread, the predecessor is an anchor for this attempt and owns no
// snapshot. Both kinds of stage require that record until final publication.
func stageSuccessor(path string, claim idleClaim, reservation *idleReservation) (idleClaim, bool, error) {
	if claim.Directory == "" || !validClaimDirectory(claim.Directory) {
		return idleClaim{}, false, errors.New("successor requires an attempt directory")
	}
	if _, _, err := locateIdle(path); !errors.Is(err, os.ErrNotExist) {
		return idleClaim{}, false, errors.Join(errors.New("continuation already has a recoverable claim"), err)
	}

	claim.ThreadKey = filepath.Base(path)
	held := path + "." + claim.Directory
	var prior idleClaim
	var removeAnchor bool
	defer func() {
		if removeAnchor {
			_ = os.Remove(held)
		}
	}()
	if reservation == nil {
		if _, err := os.Lstat(held); !errors.Is(err, os.ErrNotExist) {
			return idleClaim{}, false, errors.Join(errors.New("successor attempt already has an anchor"), err)
		}
		prior = idleClaim{
			Evidence: claim.Evidence, Model: claim.Model, Reasoning: claim.Reasoning,
			ReadOnly: claim.ReadOnly, ThreadKey: claim.ThreadKey,
		}
		installed, err := publishIdle(held, prior)
		removeAnchor = installed
		if err != nil {
			return idleClaim{}, false, err
		}
	} else {
		if reservation.path != path || reservation.phase != claimConsumed || reservation.held != held {
			return idleClaim{}, false, errors.New("successor does not follow the consumed continuation")
		}
		prior = reservation.claim
	}

	digest, err := claimDigest(prior)
	if err != nil {
		return idleClaim{}, false, err
	}
	claim.Predecessor = digest
	if _, err := readClaimPredecessor(path, claim); err != nil {
		return idleClaim{}, false, err
	}
	staged, err := publishIdle(path+".successor", claim)
	if staged {
		removeAnchor = false
	}
	return claim, staged, err
}

func promoteSuccessor(path string, syncDirectory func(string) error) error {
	if err := os.Rename(path+".successor", path); err != nil {
		return err
	}
	return syncDirectory(filepath.Dir(path))
}

func claimDigest(claim idleClaim) (string, error) {
	data, err := json.Marshal(claim)
	if err != nil {
		return "", err
	}
	digest := sha256.Sum256(data)
	return hex.EncodeToString(digest[:]), nil
}

func validClaimDigest(value string) bool {
	if len(value) != 2*sha256.Size {
		return false
	}
	_, err := hex.DecodeString(value)
	return err == nil
}

func readClaimPredecessor(path string, claim idleClaim) (idleClaim, error) {
	if claim.Predecessor == "" {
		return idleClaim{}, nil
	}
	prior, err := readIdle(path + "." + claim.Directory)
	if err != nil {
		return idleClaim{}, err
	}
	digest, err := claimDigest(prior)
	if err != nil || digest != claim.Predecessor || prior.Directory == claim.Directory ||
		prior.Evidence != claim.Evidence || prior.Model != claim.Model || prior.Reasoning != claim.Reasoning || prior.ReadOnly != claim.ReadOnly {
		return idleClaim{}, errors.New("successor does not match the exact consumed claim")
	}
	return prior, nil
}

// A crash after promotion can leave the predecessor behind. Before another
// dispatch can consume this successor, finish retiring the old generation so
// an outdated stage cannot be accepted against that consumed claim again.
func retireClaimPredecessor(path string, claim idleClaim, syncDirectory func(string) error) error {
	if claim.Predecessor == "" {
		return nil
	}
	directory := filepath.Dir(path)
	prior, err := readClaimPredecessor(path, claim)
	if errors.Is(err, os.ErrNotExist) {
		return syncDirectory(directory)
	}
	if err != nil {
		return err
	}
	// Keep the exact predecessor record until its evidence has been removed
	// durably. If deletion or sync fails, the next owner can retry both.
	if prior.Directory != "" {
		attempt := evidenceDirectory(directory, prior.Directory)
		if err := os.RemoveAll(attempt); err != nil {
			return err
		}
		if err := syncDirectory(filepath.Dir(attempt)); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	if err := os.Remove(path + "." + claim.Directory); err != nil {
		return err
	}
	return syncDirectory(directory)
}

// publishIdle reports whether the rename installed the claim even if the
// subsequent metadata sync failed. Its referenced evidence must then be kept.
func publishIdle(path string, claim idleClaim) (bool, error) {
	file, err := os.CreateTemp(filepath.Dir(path), ".idle-*")
	if err != nil {
		return false, err
	}
	defer os.Remove(file.Name())
	writeErr := json.NewEncoder(file).Encode(claim)
	if writeErr == nil {
		writeErr = file.Sync()
	}
	closeErr := file.Close()
	if writeErr != nil || closeErr != nil {
		return false, errors.Join(writeErr, closeErr)
	}
	if err := os.Rename(file.Name(), path); err != nil {
		return false, err
	}
	return true, appserversupervisor.SyncDirectory(filepath.Dir(path))
}
