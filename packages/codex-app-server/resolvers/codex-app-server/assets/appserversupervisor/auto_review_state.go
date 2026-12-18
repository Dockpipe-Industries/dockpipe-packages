package appserversupervisor

import "crypto/sha256"

// Auto-reviews are provider reports, never requests for a local decision.
// One item may have several reviews. Network reviews may have no target item.
type autoReviewState struct {
	number  int
	started int64
	target  string
	action  [sha256.Size]byte
	outcome string
}
