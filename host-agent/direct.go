package main

// direct.go — per-harness drivers that read harnesses' own session
// stores, for machines without herdr (and for harnesses herdr doesn't
// manage, like a desktop hermes). Store-first: a session file that was
// touched recently IS the agent; a live process refines the state.
//
// States stay honest (spec §4): working = store touched inside
// workWindow; idle = quiet but a live process confirms the harness is
// running (Linux /proc); unknown = recent activity we can't confirm
// (no /proc on Windows). We never report "blocked" — reading that
// needs the TUI, which is herdr's job.
//
// Ownership is decided per harness at collect time: whatever herdr
// reports, the direct driver drops (see collect in main.go). A session
// is named harness@<short-id>, disjoint from herdr's name@pane space.

import (
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	workWindow = 2 * time.Minute
	idleWindow = 24 * time.Hour
)

// jsonlSpec describes a harness whose sessions are per-session .jsonl
// files under a directory of $HOME.
type jsonlSpec struct {
	harness string // hub harness name
	rel     string // store dir, relative to $HOME
}

// defaultDirectDrivers is what a nil direct_drivers config means.
// What actually gets reported is this minus the harnesses herdr
// reports (collect filters them), so herdr-enabled machines gain only
// what herdr doesn't manage.
var defaultDirectDrivers = []string{"claude", "codex", "pi", "hermes"}

var jsonlStores = map[string]jsonlSpec{
	"claude": {"claude", ".claude/projects"},
	"codex":  {"codex", ".codex/sessions"},
	"pi":     {"pi", ".pi/agent/sessions"},
}

// hermesStore is one daemon per machine, not per-session files: the
// state database's mtime is both identity and activity (hermes writes
// it whenever it does anything, so a quiet db means a quiet hermes).
const hermesDB = ".hermes/state.db"
const hermesWAL = ".hermes/state.db-wal"

// DirectDriver reports agents found in the harnesses' own stores.
type DirectDriver struct {
	// Home overrides $HOME for tests; empty means the real home.
	Home    string
	Harness []string // which harnesses to scan; nil means all jsonl + hermes
}

func (d *DirectDriver) Name() string { return "direct" }

func (d *DirectDriver) home() (string, error) {
	if d.Home != "" {
		return d.Home, nil
	}
	return os.UserHomeDir()
}

func (d *DirectDriver) enabled(harness string) bool {
	if len(d.Harness) == 0 {
		return true
	}
	for _, h := range d.Harness {
		if h == harness {
			return true
		}
	}
	return false
}

func (d *DirectDriver) Agents() ([]Agent, error) {
	home, err := d.home()
	if err != nil {
		return nil, err
	}
	alive := scanProcesses(home) // nil on platforms without /proc

	var out []Agent
	for _, spec := range jsonlStores {
		if !d.enabled(spec.harness) {
			continue
		}
		agents := scanJSONL(home, spec, alive)
		out = append(out, agents...)
	}
	if d.enabled("hermes") {
		if a := hermesAgent(home); a.Agent != "" {
			out = append(out, a)
		}
	}
	return out, nil
}

// scanJSONL walks one harness's store and reports every session file
// touched inside idleWindow. Name is harness@<short-id>; Detail is the
// session's project directory (claude/pi) or day path (codex).
func scanJSONL(home string, spec jsonlSpec, alive map[string]bool) []Agent {
	root := filepath.Join(home, filepath.FromSlash(spec.rel))
	var out []Agent
	_ = filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
		if err != nil || entry.IsDir() || !strings.HasSuffix(entry.Name(), ".jsonl") {
			return nil // unreadable or missing store: this harness is just not here
		}
		info, err := entry.Info()
		if err != nil {
			return nil
		}
		since := time.Since(info.ModTime())
		if since > idleWindow {
			return nil
		}
		agent := Agent{
			Agent:   spec.harness + "@" + shortID(entry.Name()),
			Harness: spec.harness,
			State:   classify(spec.harness, since, alive),
			Detail:  detail(root, path),
		}
		if agent.State != "" {
			out = append(out, agent)
		}
		return nil
	})
	return out
}

// classify picks the state from activity age and process liveness.
// Empty means "don't report": on Linux an old-but-quiet session with
// no live process is a dead session, not an agent.
func classify(harness string, since time.Duration, alive map[string]bool) string {
	switch {
	case since <= workWindow:
		return "working"
	case alive[harness]:
		return "idle"
	case alive == nil:
		// No process table here (Windows): can't tell a quiet session
		// from a dead one, so say so instead of guessing idle.
		return "unknown"
	}
	return ""
}

// hermesAgent reports the machine's hermes daemon, if its store was
// touched inside idleWindow. The WAL file carries the newest writes.
func hermesAgent(home string) Agent {
	db := filepath.Join(home, filepath.FromSlash(hermesDB))
	wal := db + "-wal"
	fresh := db
	if _, err := os.Stat(wal); err == nil {
		fresh = wal
	} else if _, err := os.Stat(db); err != nil {
		return Agent{} // no hermes here
	}
	info, err := os.Stat(fresh)
	if err != nil {
		return Agent{}
	}
	since := time.Since(info.ModTime())
	if since > idleWindow {
		return Agent{}
	}
	state := "working"
	if since > workWindow {
		state = "unknown" // quiet db: daemon may be idle or gone; mtime can't say
	}
	host, err := os.Hostname()
	if err != nil || host == "" {
		host = "local"
	}
	if len(host) > 12 {
		host = host[:12]
	}
	return Agent{Agent: "hermes@" + strings.ToLower(host),
		Harness: "hermes", State: state, Detail: hermesDB}
}

// shortID turns a session filename into a short stable id: the last
// dash/underscore token, hex-ish, cut to 8 chars — e.g. the uuid tail
// of codex's rollout-2026-12-16T19-14-45-abcdef….jsonl or pi's
// 2026-12-09T01-42-27-832Z_01a25877-….jsonl.
func shortID(base string) string {
	name := strings.TrimSuffix(base, ".jsonl")
	tok := name
	for _, sep := range []string{"-", "_"} {
		if i := strings.LastIndex(name, sep); i >= 0 {
			tok = name[i+1:]
		}
	}
	if len(tok) > 8 {
		tok = tok[:8]
	}
	if tok == "" {
		tok = name
		if len(tok) > 8 {
			tok = tok[:8]
		}
	}
	return tok
}

func detail(root, path string) string {
	rel, err := filepath.Rel(root, filepath.Dir(path))
	if err != nil || rel == "." {
		return ""
	}
	return filepath.ToSlash(rel)
}
