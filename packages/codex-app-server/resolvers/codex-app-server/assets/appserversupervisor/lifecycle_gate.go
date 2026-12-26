package appserversupervisor

// lifecycleGate serializes operations that change provider lifecycle state.
// Context-aware callers can leave the queue without interrupting its owner.
type lifecycleGate struct {
	regular   lifecycleSlot
	interrupt lifecycleSlot
}
