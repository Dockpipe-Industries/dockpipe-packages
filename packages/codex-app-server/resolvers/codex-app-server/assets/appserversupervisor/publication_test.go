package appserversupervisor

import (
	"context"
	"errors"
	"testing"
	"time"

	"dockpipe.packages/codex-app-server/providersession"
)

func TestShutdownWhileLaunchIsPendingReapsLateChild(t *testing.T) {
	child := newFakeChild()
	launching := make(chan struct{})
	release := make(chan struct{})
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) {
		close(launching)
		<-release
		return child, nil
	}}, testDeadlines())
	started := make(chan error, 1)
	go func() { started <- s.Start(context.Background()) }()
	<-launching
	if err := s.Shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
	close(release)
	if err := <-started; err == nil {
		t.Fatal("late child installed")
	}
	select {
	case <-child.wait:
	case <-time.After(time.Second):
		t.Fatal("late child was not reaped")
	}
}

func TestDisconnectWhenConsumerIsStalled(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	if err := startInitialized(t, s, child, ""); err != nil {
		t.Fatal(err)
	}
	for len(s.events) < cap(s.events) {
		s.events <- providersession.Event{}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := s.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	if child.killed() != 1 {
		t.Fatal("cleanup depended on draining events")
	}
}

func TestDisconnectAuditFailureNotifiesConsumer(t *testing.T) {
	child := newFakeChild()
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return child, nil }}, testDeadlines())
	s.audit = newAuditJournal(s.session, s.recoveryEvidence, &failingAuditStore{err: errors.New("disk unavailable")})
	s.disconnect(DisconnectShutdown)
	if event := nextEvent(t, s); event.Summary != string(DisconnectAuditFailure) {
		t.Fatalf("unexpected failure report: %v", event)
	}
}

func TestConfirmedTextSurvivesExitUntilConsumed(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return newFakeChild(), nil }}, testDeadlines())
	s.completedTurnText = "answer"
	s.completedTurnTextReady = true
	s.disconnect(DisconnectChildExit)
	if text, ok := s.CompletedTurnText(); !ok || text != "answer" {
		t.Fatal("confirmed final answer lost")
	}
	if _, ok := s.CompletedTurnText(); ok {
		t.Fatal("confirmed answer retained after consumption")
	}
}

func TestPublicationWaitsForEarlierReservedEvent(t *testing.T) {
	s := newTestSupervisor(t, fakeLauncher{start: func(context.Context) (Child, error) { return newFakeChild(), nil }}, testDeadlines())
	event := providersession.Event{
		ContractVersion: providersession.ContractVersion, Sequence: 1, OccurredAt: nowUTC(),
		Session: s.session, Kind: providersession.EventStateChanged, State: providersession.StateReady, Summary: "initialized",
	}
	s.sequence = 2
	later := event
	later.Sequence = 2
	done := make(chan bool, 1)
	go func() { done <- s.publish(later, "initialization", "completed", "ready") }()
	if !s.publish(event, "initialization", "completed", "ready") || !<-done {
		t.Fatal("ordered events failed")
	}
	if nextEvent(t, s).Sequence != 1 || nextEvent(t, s).Sequence != 2 {
		t.Fatal("events delivered out of order")
	}
}
