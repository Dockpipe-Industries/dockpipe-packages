package appserversupervisor

// HostLauncher starts one executable directly with inherited host placement.
// It deliberately does not invoke a shell and discards stderr rather than
// retaining provider output.
type HostLauncher struct {
	Executable     string
	Args           []string
	ReadOnly       bool
	StableWire     bool
	inspectionOnly bool
	inspectSection InspectionSection
	detachedReview *LifecyclePolicy
}
