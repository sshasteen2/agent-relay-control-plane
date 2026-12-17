package main

// direct.go — per-harness drivers that read harnesses' own session
// stores, for machines without herdr (and for harnesses herdr doesn't
// manage, like a desktop hermes). Store-first: a session file that was
// touched recently IS the agent; a live process refines the state.
//
// States stay honest (spec §4) and only claim what the store can
// prove:
//   - working: the store was touched inside workWindow.
//   - idle: quiet, but live processes of that harness exist — and the
//     driver never claims more idle sessions than there are live
//     processes (newest first). We can't tie a quiet file to a
//     specific process, so we don't claim more than exist.
//   - Platforms without a process table (Windows, macOS): only
//     working rows; we can't back anything else.
// Quiet sessions with no live process, and everything older than
// idleWindow, are simply not reported: a dead session is not an
// agent. We never report "blocked" — that needs the TUI, which is
// herdr's job. Detail is left empty: the encoded project directory
// would leak the working directory to every agent that can read the
// status view.
//
// Ownership is decided per harness at collect time: whatever herdr
// reports, the direct driver drops (see collect in main.go). A session
// is named harness@<short-id>, disjoint from herdr's name@pane space.

import (
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

const (
	workWindow = 2 * time.Minute
	idleWindow = 24 * time.Hour
	// A store file dated more than this far in the future is a skewed
	// clock (restored snapshot, VM rollback), not evidence of
	// activity; within the tolerance we just clamp to fresh.
	clockSkew = 5 * time.Minute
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
		if a := hermesAgent(home, alive); a.Agent != "" {
			out = append(out, a)
		}
	}
	return out, nil
}

// quietSession is a session id with recent-enough activity to
// consider, waiting on the process count to see if it makes the cut.
type quietSession struct {
	id    string
	mtime time.Time
}

// scanJSONL walks one harness's store. Fresh sessions are working.
// Quiet ones make the idle cut only while live processes last —
// newest first, never more than the process count, and only where a
// process table exists at all.
func scanJSONL(home string, spec jsonlSpec, alive map[string]int) []Agent {
	root := filepath.Join(home, filepath.FromSlash(spec.rel))
	var working []Agent
	var quiet []quietSession
	_ = filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
		if err != nil || entry.IsDir() || !strings.HasSuffix(entry.Name(), ".jsonl") {
			return nil // unreadable or missing store: this harness is just not here
		}
		if strings.Contains(filepath.ToSlash(path), "/subagents/") {
			return nil // claude subagent transcripts are not separate agents
		}
		info, err := entry.Info()
		if err != nil {
			return nil
		}
		since := time.Since(info.ModTime())
		if since < -clockSkew {
			return nil // future-dated: a skewed clock, not activity
		}
		if since < 0 {
			since = 0
		}
		if since > idleWindow {
			return nil
		}
		id := shortID(entry.Name())
		if id == "" {
			return nil // ".jsonl" or all-separators: no id to report
		}
		if since <= workWindow {
			working = append(working, Agent{
				Agent:   spec.harness + "@" + id,
				Harness: spec.harness,
				State:   "working",
			})
			return nil
		}
		quiet = append(quiet, quietSession{id: id, mtime: info.ModTime()})
		return nil
	})
	if alive == nil || alive[spec.harness] == 0 || len(quiet) == 0 {
		return working // no process verdict, or nothing alive to back idle
	}
	sort.Slice(quiet, func(i, j int) bool { return quiet[i].mtime.After(quiet[j].mtime) })
	n := alive[spec.harness]
	if n > len(quiet) {
		n = len(quiet)
	}
	for _, q := range quiet[:n] {
		working = append(working, Agent{
			Agent:   spec.harness + "@" + q.id,
			Harness: spec.harness,
			State:   "idle",
		})
	}
	return working
}

// hermesAgent reports the machine's hermes daemon. The WAL file
// carries the newest writes, so a fresh WAL is working; on Linux a
// quiet database with a live hermes process is idle, and anything
// quieter than that is not an agent anymore.
func hermesAgent(home string, alive map[string]int) Agent {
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
	if since < -clockSkew {
		return Agent{} // future-dated: a skewed clock, not activity
	}
	if since < 0 {
		since = 0
	}
	if since > idleWindow {
		return Agent{}
	}
	if since > workWindow {
		// Quiet db: the mtime can't say idle by itself. Only a live
		// process can back it, and only where a process table exists.
		if alive == nil || alive["hermes"] == 0 {
			return Agent{}
		}
		since = workWindow + 1 // fall through to idle below
	}
	host, err := os.Hostname()
	if err != nil || host == "" {
		host = "local"
	}
	if len(host) > 12 {
		host = host[:12]
	}
	state := "working"
	if since > workWindow {
		state = "idle"
	}
	return Agent{Agent: "hermes@" + strings.ToLower(host),
		Harness: "hermes", State: state}
}

// shortID turns a session filename into a short stable id: the tail
// after the LAST separator in the name — the random part of the id, so
// sessions started seconds apart don't share one (pi stamps its uuid
// with a timestamp, so its leading group collides). Cut to 8 chars.
// Returns "" for names with no id in them at all (".jsonl" itself).
func shortID(base string) string {
	name := strings.TrimSuffix(base, ".jsonl")
	if name == "" {
		return ""
	}
	cut := -1
	if i := strings.LastIndex(name, "-"); i > cut {
		cut = i
	}
	if i := strings.LastIndex(name, "_"); i > cut {
		cut = i
	}
	tok := name
	if cut >= 0 && cut+1 < len(name) {
		tok = name[cut+1:]
	}
	if tok == "" || cut == len(name)-1 {
		// Name ends in a separator (or only has one): use the stem.
		tok = strings.TrimRight(name, "-_")
	}
	if len(tok) > 8 {
		tok = tok[:8]
	}
	return tok
}
