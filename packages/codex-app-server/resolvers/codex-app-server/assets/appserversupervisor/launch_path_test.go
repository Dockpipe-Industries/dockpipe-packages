package appserversupervisor

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestHostLauncherAcceptsCanonicalNativeReleaseAliases(t *testing.T) {
	for _, name := range []string{"codex-aarch64-apple-darwin", "codex-x86_64-unknown-linux-musl", "codex-aarch64-pc-windows-msvc.exe"} {
		launcher := HostLauncher{Executable: filepath.Join(t.TempDir(), name), Args: []string{"app-server", "--stdio"}}
		if err := launcher.validateLaunch(); err != nil {
			t.Fatalf("native alias %s rejected: %v", name, err)
		}
	}
	if allowedCodexTarget("codex-unchecked-target") {
		t.Fatal("arbitrary target alias accepted")
	}
}

func TestHostLaunchFiltersPathAndFreezesExecutableAlias(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX symlink and env-interpreter execution")
	}
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	workspace, tools := filepath.Join(root, "workspace"), filepath.Join(root, "tools")
	for _, directory := range []string{workspace, tools} {
		if err := os.Mkdir(directory, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	previous, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(workspace); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chdir(previous) })
	external := filepath.Join(tools, "codex-aarch64-apple-darwin")
	if err := os.WriteFile(external, []byte("#!/usr/bin/env node\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(tools, "node"), []byte("#!/bin/sh\nprintf 'trusted:%s\\n' \"$PATH\"\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(workspace, "node"), []byte("#!/bin/sh\nprintf 'untrusted\\n'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(tools, alias); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(external, filepath.Join(tools, "codex")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", strings.Join([]string{".", workspace, alias}, string(os.PathListSeparator)))
	launcher := HostLauncher{Executable: filepath.Join(alias, "codex"), Args: []string{"app-server", "--stdio"}}
	selected, environment, err := checkedHostLaunch(launcher.Executable)
	if err != nil || selected != external {
		t.Fatalf("canonical native selection = %s, %v", selected, err)
	}
	for _, value := range environment {
		if strings.HasPrefix(value, "PATH=") && value != "PATH="+tools {
			t.Fatalf("unsafe PATH inherited: %s", value)
		}
	}
	child, err := launcher.Start(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	_ = child.Stdin().Close()
	result := make(chan struct {
		output []byte
		err    error
	}, 1)
	go func() {
		output, readErr := io.ReadAll(child.Stdout())
		waitErr := child.Wait()
		if readErr != nil {
			waitErr = readErr
		}
		result <- struct {
			output []byte
			err    error
		}{output, waitErr}
	}()
	select {
	case value := <-result:
		if value.err != nil || strings.TrimSpace(string(value.output)) != "trusted:"+tools {
			t.Fatalf("inherited interpreter lookup = %q, %v", value.output, value.err)
		}
	case <-time.After(time.Second):
		_ = child.Kill()
		t.Fatal("launcher fixture did not finish")
	}
	_ = child.Stdout().Close()
}
