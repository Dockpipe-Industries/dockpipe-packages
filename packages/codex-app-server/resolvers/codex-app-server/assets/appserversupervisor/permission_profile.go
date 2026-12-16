package appserversupervisor

type permissionProfile struct {
	ID      string `json:"id"`
	Allowed *bool  `json:"allowed"`
}
