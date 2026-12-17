package main

import (
	"errors"
	"io"
	"log/slog"
	"strings"
	"testing"
)

// Captured live from herdr 0.9.5: `herdr agent list` with one codex
// agent running in an isolated test session.
const herdrFixture = `{"id":"cli:agent:list","result":{"agents":[{"agent":"codex","agent_status":"idle","cwd":"/home/devin","focused":true,"foreground_cwd":"/home/devin","interactive_ready":true,"name":"t1","pane_id":"w1:p1","revision":2,"state_change_seq":1,"tab_id":"w1:t1","terminal_id":"term_6629d9f7476421","terminal_title":"devin","terminal_title_stripped":"devin","workspace_id":"w1"}],"type":"agent_list"}}`

const herdrErrFixture = `{"id":"cli:agent:list","error":{"code":"server_not_running","message":"no herdr server is running at /home/devin/.config/herdr/herdr.sock; run ` + "`herdr`" + ` to start or attach it"}}`

func TestParseHerdrAgents(t *testing.T) {
	agents, err := parseHerdrAgents([]byte(herdrFixture))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if len(agents) != 1 {
		t.Fatalf("want 1 agent, got %d", len(agents))
	}
	a := agents[0]
	if a.Agent != "t1" || a.Harness != "codex" || a.State != "idle" || a.Detail != "w1:p1" {
		t.Fatalf("unexpected mapping: %+v", a)
	}
}

func TestParseHerdrError(t *testing.T) {
	_, err := parseHerdrAgents([]byte(herdrErrFixture))
	if err == nil || !strings.Contains(err.Error(), "server_not_running") {
		t.Fatalf("want herdr error, got %v", err)
	}
}

func TestNormalizeState(t *testing.T) {
	for _, s := range []string{"working", "standby", "blocked", "idle", "done", "dropped", "unknown"} {
		if normalizeState(s) != s {
			t.Errorf("state %q should pass through", s)
		}
	}
	if normalizeState("zombie") != "unknown" {
		t.Error("unknown state should normalize to unknown")
	}
}

func TestBuildDriversStatic(t *testing.T) {
	cfg := Config{
		HerdrEnabled:  false,
		DirectDrivers: []string{}, // explicit off: statics only
		StaticAgents:  []StaticAgent{{Agent: "scraper", Harness: "custom", State: "weird"}},
	}
	drivers := BuildDrivers(cfg)
	if len(drivers) != 1 {
		t.Fatalf("want 1 driver, got %d", len(drivers))
	}
	agents, err := drivers[0].Agents()
	if err != nil {
		t.Fatalf("static driver: %v", err)
	}
	if agents[0].State != "unknown" {
		t.Errorf("bad static state should normalize to unknown, got %q", agents[0].State)
	}
	if agents[0].Harness != "custom" {
		t.Errorf("harness should be kept, got %q", agents[0].Harness)
	}
}

func TestStaticAgentEmptyHarnessFallsBackToAgent(t *testing.T) {
	cfg := Config{HerdrEnabled: false, DirectDrivers: []string{},
		StaticAgents: []StaticAgent{{Agent: "bot", State: "standby"}}}
	drivers := BuildDrivers(cfg)
	agents, _ := drivers[0].Agents()
	if agents[0].Harness != "bot" {
		t.Errorf("harness should fall back to agent name, got %q", agents[0].Harness)
	}
}

func TestParseHerdrUnnamedAgentGetsPaneSuffixedName(t *testing.T) {
	fixture := `{"id":"cli:agent:list","result":{"agents":[{"agent":"codex","agent_status":"working","name":"","pane_id":"w1:p2"}],"type":"agent_list"}}`
	agents, err := parseHerdrAgents([]byte(fixture))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if len(agents) != 1 || agents[0].Agent != "codex@w1:p2" {
		t.Fatalf("want pane-suffixed name, got %+v", agents)
	}
}

func TestValidateStaticAgents(t *testing.T) {
	ok := Config{StaticAgents: []StaticAgent{{Agent: "a"}, {Agent: "b"}}}
	if err := ValidateStaticAgents(ok); err != nil {
		t.Fatalf("valid statics rejected: %v", err)
	}
	dup := Config{StaticAgents: []StaticAgent{{Agent: "a"}, {Agent: "a"}}}
	if err := ValidateStaticAgents(dup); err == nil || !strings.Contains(err.Error(), "twice") {
		t.Fatalf("want duplicate error, got %v", err)
	}
	empty := Config{StaticAgents: []StaticAgent{{Agent: "  "}}}
	if err := ValidateStaticAgents(empty); err == nil {
		t.Fatal("want empty-name error, got nil")
	}
}

func TestCollectDedupesByDetail(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	drivers := []Driver{
		FixedDriver{A: Agent{Agent: "a", Harness: "x", State: "idle"}},
		FixedDriver{A: Agent{Agent: "a", Harness: "y", State: "working", Detail: "p9"}},
	}
	out := collect(drivers, map[string][]Agent{}, log)
	if len(out) != 2 {
		t.Fatalf("want both agents kept, got %d: %+v", len(out), out)
	}
	if out[1].Agent != "a@p9" {
		t.Errorf("collision should suffix with detail, got %q", out[1].Agent)
	}
}

type scriptedDriver struct {
	name   string
	calls  int
	script [][]Agent // a nil entry makes that call fail
}

func (s *scriptedDriver) Name() string { return s.name }
func (s *scriptedDriver) Agents() ([]Agent, error) {
	i := s.calls
	s.calls++
	if i >= len(s.script) || s.script[i] == nil {
		return nil, errors.New("driver failed")
	}
	return s.script[i], nil
}

// Reproduces the reviewed edge case: herdr reports t1, a static agent
// also declares t1, then herdr fails. The dropped copy must claim
// "t1" (so the static renames), and the stored last-known list must be
// the renamed one — otherwise the heartbeat lists t1 twice and the hub
// refuses it.
func TestCollectDroppedCopiesClaimTheirName(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	herdr := &scriptedDriver{name: "herdr", script: [][]Agent{
		{{Agent: "t1", Harness: "codex", State: "blocked", Detail: "w2:p1"}},
		nil,
	}}
	staticDrv := FixedDriver{A: Agent{
		Agent: "t1", Harness: "custom", State: "standby",
		Detail: "deliberate collision test"}}
	drivers := []Driver{herdr, staticDrv}
	lastKnown := map[string][]Agent{}

	out := collect(drivers, lastKnown, log)
	if len(out) != 2 || out[0].Agent != "t1" || out[1].Agent != "t1@deliberate collision test" {
		t.Fatalf("pass 1: %+v", out)
	}
	if got := lastKnown["static"][0].Agent; got != "t1@deliberate collision test" {
		t.Fatalf("lastKnown should store the renamed agent, got %q", got)
	}

	out = collect(drivers, lastKnown, log)
	if len(out) != 2 {
		t.Fatalf("pass 2: want 2 unique agents, got %d: %+v", len(out), out)
	}
	if out[0].Agent != "t1" || out[0].State != "dropped" || out[0].Detail != "herdr unavailable" {
		t.Fatalf("dropped copy should keep the claimed name, got %+v", out[0])
	}
	if out[1].Agent != "t1@deliberate collision test" || out[1].State != "standby" {
		t.Fatalf("static should rename again, got %+v", out[1])
	}
}
