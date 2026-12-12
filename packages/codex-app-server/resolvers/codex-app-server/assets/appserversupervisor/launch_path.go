package appserversupervisor

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// allowedCodexTarget recognizes direct native release aliases and the checked
// npm entrypoint. None of these names expands to a command shell.
func allowedCodexTarget(executable string) bool {
	name := strings.ToLower(filepath.Base(executable))
	switch name {
	case "codex", "codex.exe",
		"codex-aarch64-apple-darwin", "codex-x86_64-apple-darwin",
		"codex-aarch64-unknown-linux-musl", "codex-x86_64-unknown-linux-musl",
		"codex-aarch64-unknown-linux-gnu", "codex-x86_64-unknown-linux-gnu",
		"codex-aarch64-pc-windows-msvc.exe", "codex-x86_64-pc-windows-msvc.exe":
		return true
	}
	npmLauncher := filepath.Join("@openai", "codex", "bin", "codex.js")
	return runtime.GOOS != "windows" && filepath.IsAbs(executable) && strings.HasSuffix(filepath.Clean(executable), string(filepath.Separator)+npmLauncher)
}

func trustedLaunchDirectories(workspace string) []string {
	var directories []string
	seen := map[string]bool{}
	for _, entry := range filepath.SplitList(os.Getenv("PATH")) {
		if !filepath.IsAbs(entry) {
			continue
		}
		canonical, err := filepath.EvalSymlinks(entry)
		if err != nil || containedPath(workspace, filepath.Clean(entry)) || containedPath(workspace, canonical) {
			continue
		}
		info, err := os.Stat(canonical)
		if err != nil || !info.IsDir() || seen[canonical] {
			continue
		}
		seen[canonical] = true
		directories = append(directories, canonical)
	}
	return directories
}

// checkedHostLaunch freezes the canonical executable and inherited PATH so a
// workspace symlink or relative Node lookup cannot redirect a later launch.
func checkedHostLaunch(executable string) (string, []string, error) {
	workspace, err := os.Getwd()
	if err != nil {
		return "", nil, err
	}
	workspace, err = filepath.EvalSymlinks(workspace)
	if err != nil {
		return "", nil, err
	}
	directories := trustedLaunchDirectories(workspace)
	candidates := []string{executable}
	if !filepath.IsAbs(executable) {
		if filepath.Base(executable) != executable {
			return "", nil, errors.New("relative executable paths are not permitted")
		}
		candidates = nil
		for _, directory := range directories {
			candidates = append(candidates, filepath.Join(directory, executable))
		}
	}
	selected := ""
	for _, candidate := range candidates {
		canonical, err := filepath.EvalSymlinks(candidate)
		if err != nil || containedPath(workspace, filepath.Clean(candidate)) || containedPath(workspace, canonical) || !allowedCodexTarget(canonical) {
			continue
		}
		info, err := os.Stat(canonical)
		if err != nil || !info.Mode().IsRegular() || runtime.GOOS != "windows" && info.Mode()&0o111 == 0 {
			continue
		}
		selected = canonical
		break
	}
	if selected == "" {
		return "", nil, errors.New("installed Codex target is unavailable outside the workspace")
	}
	environment := make([]string, 0, len(os.Environ())+1)
	for _, entry := range os.Environ() {
		key, _, _ := strings.Cut(entry, "=")
		if !strings.EqualFold(key, "PATH") {
			environment = append(environment, entry)
		}
	}
	environment = append(environment, "PATH="+strings.Join(directories, string(os.PathListSeparator)))
	return selected, environment, nil
}
