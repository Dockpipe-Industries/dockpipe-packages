package appserversupervisor

import (
	"crypto/sha256"
)

type lifecycleState struct {
	threadID               string
	lastFinishedTurn       string
	goalProgressTurn       string
	goalProgressStatus     string
	compactionNoticeTurn   string
	restoredUsageTurn      string
	restoredEstimate       uint64
	manualCompaction       compactionStage
	compactionWait         *compactionWait
	copiedUsageTurns       map[string]bool
	turnID                 string
	itemID                 string
	itemType               string
	mcpServer              string
	mcpTool                string
	itemChanges            []providerFileChange
	idlePublishing         chan struct{}
	deferredIdle           bool
	earlyNotifications     []earlyNotification
	earlyNotificationBytes int
	itemStreamed           bool
	commandProcess         string
	commandWaiting         bool
	commandEndedWithCR     bool
	commandReported        bool
	active                 bool
	steerable              bool
	threadNotified         bool
	structuredReview       bool
	pendingReasoning       string
	turnNotified           bool
	threadStatus           string
	warningNotified        bool
	modelBuffering         bool
	modelVerificationShown bool
	autoReviews            map[string]autoReviewState
	errorCount             uint8
	lastErrorLabel         string
	tokenTotal             uint64
	policyKey              [sha256.Size]byte
	selectedPolicyKey      [sha256.Size]byte
	declaredRoots          map[string]bool
	pending                *pendingRequest
	cancellation           *pendingCancellation
	withdrawnQuestionID    *uint64
	requestCounter         uint64
	startPending           bool
	review                 reviewStage
	detachedParent         string
	reviewInterruptID      string
	reviewInterruptReady   chan struct{}
	readOnly               bool
	readOnlyWorkspace      string
}
