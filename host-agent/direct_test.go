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
		// claude: <uuid>.jsonl — last dash token
		"01a25877-5ef8-7776-8b6e-ee84ae764a66.jsonl": "ee84ae76",
		// codex: rollout-<timestamp>-<uuid>.jsonl — last dash token is the uuid
		"rollout-2026-12-16T19-14-45-0195abcd1234.jsonl": "0195abcd",
		// pi: <timestamp>_<uuid>.jsonl — underscore wins (applied last)
		"2026-12-09T01-42-27-832Z_01a25877-5ef8-7776-8b6e-ee84ae76.jsonl": "01a25877",
		"plain.jsonl": "plain",
		"averylongsessionnamewithoutseparators.jsonl": "averylon",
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
	touch(t, filepath.Join(home, ".claude/projects/proj/dead9999-0000-0000-0000-000000000000.jsonl"), 10*time.Minute)
	touch(t, filepath.Join(home, ".claude/projects/prod/gone8888-0000-0000-0000-000000000000.jsonl"), 25*time.Hour)
	touch(t, filepath.Join(home, ".codex/sessions/2026/12/16/rollout-2026-12-16T10-00-00-0195abcd1234.jsonl"), 45*time.Second)
	touch(t, filepath.Join(home, ".pi/agent/sessions/w/2026-12-09T01-42-27-832Z_01a25877-5ef8-7776-8b6e-ee84ae76.jsonl"), 3*time.Hour)

	// Empty alive map = processes were checked and none are alive.
	var out []Agent
	out = append(out, scanJSONL(home, jsonlStores["claude"], map[string]bool{})...)
	out = append(out, scanJSONL(home, jsonlStores["codex"], map[string]bool{})...)
	// nil = this platform has no process table (Windows): a quiet
	// session can only be "unknown".
	out = append(out, scanJSONL(home, jsonlStores["pi"], nil)...)

	got := map[string]string{}
	for _, a := range out {
		got[a.Agent] = a.State
	}
	want := map[string]string{
		"claude@ee84ae76": "working", // fresh: working without a process check
		"codex@0195abcd":  "working",
		"pi@01a25877":     "unknown", // quiet, no /proc verdict: unknown, not idle
	}
	for name, state := range want {
		if got[name] != state {
			t.Errorf("%s = %q, want %q (got all: %v)", name, got[name], state, got)
		}
	}
	// Quiet + no live process = a dead session, not an agent.
	if _, ok := got["claude@dead9999"]; ok {
		t.Errorf("quiet claude with no live process should be unreported, got %v", got)
	}
	// Outside idleWindow entirely: unreported.
	if _, ok := got["claude@gone8888"]; ok {
		t.Errorf("session outside idleWindow should be unreported, got %v", got)
	}
	// Detail is the project directory slug.
	for _, a := range out {
		if a.Agent == "claude@ee84ae76" && a.Detail != "proj" {
			t.Errorf("claude detail = %q, want \"proj\"", a.Detail)
		}
	}
}

func TestScanJSONLIdleOnLinux(t *testing.T) {
	home := t.TempDir()
	touch(t, filepath.Join(home, ".claude/projects/p/cccc3333-4444-5555-6666-777788889999.jsonl"), 10*time.Minute)
	out := scanJSONL(home, jsonlStores["claude"], map[string]bool{"claude": true})
	if len(out) != 1 || out[0].State != "idle" {
		t.Fatalf("quiet session + live process should be idle, got %+v", out)
	}
}

func TestHermesAgent(t *testing.T) {
	home := t.TempDir()
	if a := hermesAgent(home); a.Agent != "" {
		t.Fatalf("no store: should report nothing, got %+v", a)
	}
	touch(t, filepath.Join(home, ".hermes/state.db"), 30*time.Second)
	a := hermesAgent(home)
	if a.Agent == "" || a.State != "working" || a.Harness != "hermes" {
		t.Fatalf("fresh db: want working hermes, got %+v", a)
	}
	if !strings.HasPrefix(a.Agent, "hermes@") {
		t.Fatalf("name %q should be hermes@<host>", a.Agent)
	}
	// A fresh WAL counts even when the db itself is older.
	touch(t, filepath.Join(home, ".hermes/state.db"), 90*time.Minute)
	touch(t, filepath.Join(home, ".hermes/state.db-wal"), 30*time.Second)
	if a := hermesAgent(home); a.State != "working" {
		t.Fatalf("fresh WAL should mean working, got %+v", a)
	}
	// Everything quiet past idleWindow: not an agent anymore.
	touch(t, filepath.Join(home, ".hermes/state.db-wal"), 25*time.Hour)
	if a := hermesAgent(home); a.Agent != "" {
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
