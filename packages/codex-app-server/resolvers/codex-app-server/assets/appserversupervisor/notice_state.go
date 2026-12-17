package appserversupervisor

// These notices belong to the server process. Keep only their presence until
// the first accepted turn so a startup warning cannot precede the thread frame.
type noticeState uint8

const (
	noticeUnseen noticeState = iota
	noticePending
	noticePublished
)
