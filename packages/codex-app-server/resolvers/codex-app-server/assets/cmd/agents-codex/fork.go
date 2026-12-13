package main

import (
	"encoding/json"
	"errors"
)

// forkParent accepts one ordinary text start with a native parent. Explicit
// resume, attachments, review and command-output fields cannot widen that scope.
func (message inputMessage) forkParent(line []byte) (string, error) {
	fields, err := uniqueRequestFields(line)
	if err != nil {
		return "", err
	}
	for key := range fields {
		switch key {
		case "v", "op", "prompt", "read_only", "model", "reasoning", "state_dir", "question_forms", "fork_thread", "fork_attempt":
		default:
			return "", errors.New("unexpected fork request field")
		}
	}
	if message.Operation != "start" || !validText(message.Prompt) {
		return "", errors.New("fork requires an ordinary prompt")
	}
	if _, err := message.forkAttemptID(); err != nil {
		return "", err
	}
	return message.forkParentID()
}

func (message inputMessage) forkParentID() (string, error) {
	var parent string
	if json.Unmarshal(message.ForkThread, &parent) != nil || !identifier.MatchString(parent) {
		return "", errors.New("invalid native fork parent")
	}
	return parent, nil
}

func finishReservations(reservations ...*idleReservation) error {
	var err error
	for _, reservation := range reservations {
		err = errors.Join(err, reservation.finish(true))
	}
	return err
}

// releaseForkParent deliberately leaves its published continuation reusable.
// Only setup owns this pointer, including the late-setup cancellation path.
func (a *adapter) releaseForkParent() error {
	reservation := a.forkReservation
	a.forkReservation = nil
	return reservation.finish(true)
}
