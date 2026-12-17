package main

// process.go — is a harness actually running, and how many? Linux
// reads /proc (stdlib only); platforms without /proc return nil and
// callers fall back to store-only states.

import (
	"os"
	"path/filepath"
	"strings"
)

// scanProcesses maps harness name -> number of live processes. Only
// argv[0] and comm are matched (exact basename), so a claude project
// path inside someone's arguments can't fake a hit. The count caps
// how many quiet sessions may be called idle. nil means the platform
// has no /proc (Windows, macOS) — callers degrade to store-only
// states.
func scanProcesses(_ string) map[string]int {
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	alive := map[string]int{}
	for _, entry := range entries {
		if !entry.IsDir() || !isPID(entry.Name()) {
			continue
		}
		proc := filepath.Join("/proc", entry.Name())
		if hit := procName(filepath.Join(proc, "cmdline"), filepath.Join(proc, "comm")); hit != "" {
			alive[hit]++
		}
	}
	return alive
}

func isPID(name string) bool {
	for _, r := range name {
		if r < '0' || r > '9' {
			return false
		}
	}
	return name != ""
}

// procName returns the harness name of a process, or "": the first
// NUL-separated token of cmdline is argv[0]; comm is the kernel's
// 15-char name. Either matching a known harness counts.
func procName(cmdlinePath, commPath string) string {
	var argv0 string
	if raw, err := os.ReadFile(cmdlinePath); err == nil {
		if i := indexByte(raw, 0); i > 0 {
			argv0 = string(raw[:i])
		} else if len(raw) > 0 {
			argv0 = string(raw)
		}
	}
	comm := ""
	if raw, err := os.ReadFile(commPath); err == nil {
		comm = strings.TrimRight(string(raw), "\n")
	}
	for _, candidate := range []string{basename(argv0), strings.TrimSpace(comm)} {
		if _, ok := jsonlStores[candidate]; ok || candidate == "hermes" {
			return candidate
		}
	}
	return ""
}

func basename(path string) string {
	if i := strings.LastIndexByte(path, '/'); i >= 0 {
		return path[i+1:]
	}
	return path
}

func indexByte(b []byte, c byte) int {
	for i, x := range b {
		if x == c {
			return i
		}
	}
	return -1
}
