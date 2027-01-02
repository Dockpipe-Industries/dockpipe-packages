package appserversupervisor

import (
	"io"
	"os/exec"
)

type commandChild struct {
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	stdout io.ReadCloser
}
