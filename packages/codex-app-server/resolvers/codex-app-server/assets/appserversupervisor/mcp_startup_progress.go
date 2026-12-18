package appserversupervisor

// Startup can precede the thread/start response. Wait for the accepted turn
// before projecting any counts and never retain server names or diagnostics.
type mcpStartupProgress struct {
	status    map[mcpStartupKey]string
	lastLabel string
	labels    int
	overflow  bool
}
