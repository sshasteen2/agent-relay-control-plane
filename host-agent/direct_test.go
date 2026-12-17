package main

import (
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func TestShortID(t *testing.T) {
	cases := map[string]string{
		// claude: <uuid>.jsonl — tail after the last dash (random part)
		"01a25877-5ef8-7776-8b6e-ee84ae764a66.jsonl": "ee84ae76",
		// codex: rollout-<timestamp>-<uuid>.jsonl — same rule
		"rollout-2026-12-16T19-14-45-0195abcd1234.jsonl": "0195abcd",
		// pi: <timestamp>_<uuidv7>.jsonl — the uuid's LEADING group is
		// its timestamp, so the id must come from the random tail
		// instead; the last dash in the whole name is the uuid's last
		// internal dash.
		"2026-12-09T01-42-27-832Z_0199aabb-5ef8-7776-8b6e-ee84ae764a66.jsonl": "ee84ae76",
		"plain.jsonl": "plain",
		"averylongsessionnamewithoutseparators.json": "averylon",
	}
	for base, want := range cases {
		if got := shortID(base); got != want {
			t.Errorf("shortID(%q) = %q, want %q", base, got, want)
		}
	}
}

func touch(t *testing.T, path string, age time.Duration) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	stamp := time.Now().Add(-age)
	if err := os.WriteFile(path, []byte("{}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, stamp, stamp); err != nil {
		t.Fatal(err)
	}
}

func TestScanJSONLStates(t *testing.T) {
	home := t.TempDir()
	touch(t, filepath.Join(home, ".claude/projects/proj/01a25877-5ef8-7776-8b6e-ee84ae764a66.jsonl"), 30*time.Second)
	touch(t, filepath.Join(home, ".claude/projects/proj/quiet1222-0000-0000-0000-000000aa.jsonl"), 10*time.Minute)
	touch(t, filepath.Join(home, ".claude/projects/proj/quiet2333-0000-0000-0000-000000bb.jsonl"), 30*time.Minute)
	touch(t, filepath.Join(home, ".claude/projects/proj/quiet3444-0000-0000-0000-000000cc.jsonl"), 50*time.Minute)
	touch(t, filepath.Join(home, ".claude/projects/proj/dead9999-0000-0000-0000-000000000000/subagents/helper.jsonl"), 30*time.Second)

	// Two live claude processes: the two newest quiet sessions may be
	// idle; the third waits (nothing backs it). Subagent transcripts
	// never count. Detail stays empty — no working-directory leaks.
	out := scanJSONL(home, jsonlStores["claude"], map[string]int{"claude": 2})
	got := map[string]string{}
	for _, a := range out {
		got[a.Agent] = a.State
		if a.Detail != "" {
			t.Errorf("direct agents must not set detail, got %q", a.Detail)
		}
	}
	if got["claude@ee84ae76"] != "working" {
		t.Errorf("fresh session should be working, got %v", got)
	}
	if got["claude@000000aa"] != "idle" || got["claude@000000bb"] != "idle" {
		t.Errorf("the two newest quiet sessions should be idle, got %v", got)
	}
	if _, ok := got["claude@00000003"]; ok {
		t.Errorf("only 2 live processes: the third quiet session must not be idle, got %v", got)
	}
	if len(out) != 3 {
		t.Errorf("subagent transcript should not be an agent; got %d rows: %v", len(out), out)
	}
}

func TestScanJSONLNoBacking(t *testing.T) {
	home := t.TempDir()
	touch(t, filepath.Join(home, ".claude/projects/p/cccc3333-4444-5555-6666-777788889999.jsonl"), 10*time.Minute)

	// Quiet with no live process: a dead session, not an agent.
	if out := scanJSONL(home, jsonlStores["claude"], map[string]int{}); len(out) != 0 {
		t.Fatalf("quiet + zero live processes should be unreported, got %v", out)
	}
	// No process table at all (Windows, macOS): only working is
	// provable, so quiet sessions are unreported.
	if out := scanJSONL(home, jsonlStores["claude"], nil); len(out) != 0 {
		t.Fatalf("no process table: quiet sessions must be unreported, got %v", out)
	}
	// Fresh is still working — that much the store proves everywhere.
	touch(t, filepath.Join(home, ".codex/sessions/2026/12/16/rollout-2026-12-16T10-00-00-0195abcd1234.jsonl"), 45*time.Second)
	out := scanJSONL(home, jsonlStores["codex"], nil)
	if len(out) != 1 || out[0].Agent != "codex@0195abcd" || out[0].State != "working" {
		t.Fatalf("fresh codex without a process table should be working, got %v", out)
	}
}

func TestHermesAgent(t *testing.T) {
	home := t.TempDir()
	if a := hermesAgent(home, nil); a.Agent != "" {
		t.Fatalf("no store: should report nothing, got %+v", a)
	}
	touch(t, filepath.Join(home, ".hermes/state.db"), 30*time.Second)
	a := hermesAgent(home, nil)
	if a.Agent == "" || a.State != "working" || a.Harness != "hermes" {
		t.Fatalf("fresh db: want working hermes, got %+v", a)
	}
	if !strings.HasPrefix(a.Agent, "hermes@") {
		t.Fatalf("name %q should be hermes@<host>", a.Agent)
	}
	if a.Detail != "" {
		t.Errorf("direct agents must not set detail, got %q", a.Detail)
	}
	// A fresh WAL counts even when the db itself is older.
	touch(t, filepath.Join(home, ".hermes/state.db"), 90*time.Minute)
	touch(t, filepath.Join(home, ".hermes/state.db-wal"), 30*time.Second)
	if a := hermesAgent(home, nil); a.State != "working" {
		t.Fatalf("fresh WAL should mean working, got %+v", a)
	}
	// Quiet db with a live hermes process: idle.
	touch(t, filepath.Join(home, ".hermes/state.db-wal"), 30*time.Minute)
	if a := hermesAgent(home, map[string]int{"hermes": 1}); a.State != "idle" {
		t.Fatalf("quiet db + live process should be idle, got %+v", a)
	}
	// Quiet with no process table: unreported — can't back idle.
	if a := hermesAgent(home, nil); a.Agent != "" {
		t.Fatalf("quiet db without a process table should be unreported, got %+v", a)
	}
	// Quiet with a dead process: not an agent anymore.
	if a := hermesAgent(home, map[string]int{}); a.Agent != "" {
		t.Fatalf("quiet db with no live process should be unreported, got %+v", a)
	}
	// Everything quiet past idleWindow: not an agent anymore.
	touch(t, filepath.Join(home, ".hermes/state.db-wal"), 25*time.Hour)
	if a := hermesAgent(home, map[string]int{"hermes": 1}); a.Agent != "" {
		t.Fatalf("store quiet past idleWindow: should report nothing, got %+v", a)
	}
}

// fake drivers for the collect ownership tests.
type fakeDriver struct {
	name   string
	agents []Agent
	err    error
}

func (f *fakeDriver) Name() string             { return f.name }
func (f *fakeDriver) Agents() ([]Agent, error) { return f.agents, f.err }

func TestCollectOwnershipFilter(t *testing.T) {
	herdr := &fakeDriver{name: "herdr", agents: []Agent{
		{Agent: "t-claude", Harness: "claude", State: "blocked", Detail: "w1:p2"},
		{Agent: "t-codex", Harness: "codex", State: "idle", Detail: "w1:p3"},
	}}
	direct := &fakeDriver{name: "direct", agents: []Agent{
		{Agent: "claude@aaaa1111", Harness: "claude", State: "working"},
		{Agent: "hermes@thishost", Harness: "hermes", State: "working"},
	}}
	out := collect([]Driver{herdr, direct}, map[string][]Agent{}, testLogger())
	got := map[string]bool{}
	for _, a := range out {
		got[a.Agent] = true
	}
	if got["claude@aaaa1111"] {
		t.Errorf("herdr reported claude; direct claude must be dropped, got %v", got)
	}
	if !got["hermes@thishost"] {
		t.Errorf("hermes is not herdr-managed; direct hermes must survive, got %v", got)
	}
	if !got["t-claude"] || !got["t-codex"] {
		t.Errorf("herdr's own agents must pass through, got %v", got)
	}
}

func TestCollectOwnershipSurvivesHerdrFailure(t *testing.T) {
	herdr := &fakeDriver{name: "herdr", err: errStatic("socket gone")}
	lastKnown := map[string][]Agent{"herdr": {
		{Agent: "t-claude", Harness: "claude", State: "idle", Detail: "w1:p2"},
	}}
	direct := &fakeDriver{name: "direct", agents: []Agent{
		{Agent: "claude@aaaa1111", Harness: "claude", State: "working"},
	}}
	out := collect([]Driver{herdr, direct}, lastKnown, testLogger())
	states := map[string]string{}
	for _, a := range out {
		states[a.Agent] = a.State
	}
	if states["t-claude"] != "dropped" {
		t.Errorf("failed herdr's agent re-reported dropped, got %v", states)
	}
	if _, ok := states["claude@aaaa1111"]; ok {
		t.Errorf("direct claude must stay silent while herdr owns claude, got %v", states)
	}
}

func TestBuildDriversDirectConfig(t *testing.T) {
	if ds := BuildDrivers(Config{DirectDrivers: []string{}}); len(ds) != 0 {
		t.Errorf("explicit empty direct_drivers: want no drivers, got %d", len(ds))
	}
	found := false
	for _, d := range BuildDrivers(Config{}) { // nil: default set
		if d.Name() == "direct" {
			found = true
		}
	}
	if !found {
		t.Error("nil direct_drivers should build the direct driver")
	}
}
