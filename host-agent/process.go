package main

// process.go — is a harness actually running, and how many? Linux
// reads /proc (stdlib only); platforms without /proc return nil and
// callers fall back to store-only states.

import (
	"bytes"
	"os"
	"path/filepath"
	"strconv"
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
	uid := os.Getuid()
	alive := map[string]int{}
	for _, entry := range entries {
		if !entry.IsDir() || !isPID(entry.Name()) {
			continue
		}
		proc := filepath.Join("/proc", entry.Name())
		// Only our own processes back an idle claim — another user's
		// pi calculator (or anyone else's harness) says nothing about
		// our stores. Zombies are dead by definition.
		if !ownUid(proc, uid) || isZombie(filepath.Join(proc, "stat")) {
			continue
		}
		if hit := procName(filepath.Join(proc, "cmdline"), filepath.Join(proc, "comm")); hit != "" {
			alive[hit]++
		}
	}
	return alive
}

// ownUid reports whether /proc/<pid> belongs to the given uid, read
// from status's "Uid:" line (first field = real uid). Unreadable or
// unparseable counts as not ours: an idle claim needs positive
// evidence.
func ownUid(proc string, uid int) bool {
	raw, err := os.ReadFile(filepath.Join(proc, "status"))
	if err != nil {
		return false
	}
	for _, line := range strings.Split(string(raw), "\n") {
		if strings.HasPrefix(line, "Uid:") {
			fields := strings.Fields(line)
			if len(fields) < 2 {
				return false
			}
			n, err := strconv.Atoi(fields[1])
			return err == nil && n == uid
		}
	}
	return false
}

// isZombie reads the state character from /proc/<pid>/stat — the byte
// right after the closing paren of the comm field.
func isZombie(statPath string) bool {
	raw, err := os.ReadFile(statPath)
	if err != nil {
		return false
	}
	if i := bytes.LastIndexByte(raw, ')'); i+2 < len(raw) {
		return raw[i+2] == 'Z'
	}
	return false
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
