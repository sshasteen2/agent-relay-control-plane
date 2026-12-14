package main

import (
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
		HerdrEnabled: false,
		StaticAgents: []StaticAgent{{Agent: "scraper", Harness: "custom", State: "weird"}},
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
	cfg := Config{HerdrEnabled: false, StaticAgents: []StaticAgent{{Agent: "bot", State: "standby"}}}
	drivers := BuildDrivers(cfg)
	agents, _ := drivers[0].Agents()
	if agents[0].Harness != "bot" {
		t.Errorf("harness should fall back to agent name, got %q", agents[0].Harness)
	}
}
