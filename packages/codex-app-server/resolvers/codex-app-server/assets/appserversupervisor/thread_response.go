package appserversupervisor

type threadResponse struct {
	Thread struct {
		ID string `json:"id"`
	} `json:"thread"`
}
