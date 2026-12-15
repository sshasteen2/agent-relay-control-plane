package main

import (
	"encoding/json"
	"os/exec"
	"strings"
)

// Agent states the hub accepts (docs/host-agent-protocol.md §4, seven
// states). Anything else a driver reports normalizes to "unknown".
var hubStates = map[string]bool{
	"working": true, "standby": true, "blocked": true, "idle": true,
	"done": true, "dropped": true, "unknown": true,
}

type Agent struct {
	Agent   string `json:"agent"`
	Harness string `json:"harness"`
	State   string `json:"state"`
	Detail  string `json:"detail,omitempty"`
}

// Driver is one source of agent state on this machine.
type Driver interface {
	Name() string
	Agents() ([]Agent, error)
}

func BuildDrivers(cfg Config) []Driver {
	var out []Driver
	if cfg.HerdrEnabled {
		out = append(out, &HerdrDriver{Bin: cfg.HerdrBin, Session: cfg.HerdrSession})
	}
	for _, sa := range cfg.StaticAgents {
		st := normalizeState(sa.State)
		harness := sa.Harness
		if harness == "" {
			harness = sa.Agent
		}
		out = append(out, FixedDriver{Agent{
			Agent: sa.Agent, Harness: harness, State: st, Detail: sa.Detail,
		}})
	}
	return out
}

func normalizeState(s string) string {
	if hubStates[s] {
		return s
	}
	return "unknown"
}

// HerdrDriver reads agent state from a local herdr server via its CLI.
// herdr does the terminal parsing; we only read its JSON. If HERDR_ENV
// is unset and no session is configured, this talks to the default
// session's socket.
type HerdrDriver struct {
	Bin     string
	Session string
}

func (h *HerdrDriver) Name() string { return "herdr" }

func (h *HerdrDriver) Agents() ([]Agent, error) {
	args := []string{}
	if h.Session != "" {
		args = append(args, "--session", h.Session)
	}
	args = append(args, "agent", "list")
	out, err := exec.Command(h.Bin, args...).Output()
	if err != nil {
		return nil, err
	}
	return parseHerdrAgents(out)
}

// herdrList matches `herdr [--session S] agent list` (herdr 0.9.x):
// {"id": "...", "result": {"agents": [...]}} or {"error": {...}}.
type herdrList struct {
	Result struct {
		Agents []struct {
			Name   string `json:"name"`
			Agent  string `json:"agent"`
			Status string `json:"agent_status"`
			PaneID string `json:"pane_id"`
		} `json:"agents"`
	} `json:"result"`
	Error *struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
}

func parseHerdrAgents(data []byte) ([]Agent, error) {
	var l herdrList
	if err := json.Unmarshal(data, &l); err != nil {
		return nil, err
	}
	if l.Error != nil {
		return nil, &herdrError{code: l.Error.Code, msg: l.Error.Message}
	}
	agents := make([]Agent, 0, len(l.Result.Agents))
	for _, a := range l.Result.Agents {
		name := a.Name
		if name == "" {
			name = a.Agent
		}
		agents = append(agents, Agent{
			Agent:   name,
			Harness: a.Agent,
			State:   normalizeState(a.Status),
			Detail:  strings.TrimSpace(a.PaneID),
		})
	}
	return agents, nil
}

type herdrError struct{ code, msg string }

func (e *herdrError) Error() string {
	if e.msg == "" {
		return "herdr: " + e.code
	}
	return "herdr: " + e.code + ": " + e.msg
}

// FixedDriver reports one config-declared agent, unchanged.
type FixedDriver struct{ A Agent }

func (FixedDriver) Name() string                  { return "static" }
func (f FixedDriver) Agents() ([]Agent, error)    { return []Agent{f.A}, nil }
