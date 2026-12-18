package main

import (
	"encoding/json"
	"os"
	"strings"
)

// StaticAgent is a config-declared agent the host agent can't discover
// by itself (no driver covers it). State is whatever the human says.
type StaticAgent struct {
	Agent   string `json:"agent"`
	Harness string `json:"harness"`
	State   string `json:"state"`
	Detail  string `json:"detail"`
}

type Config struct {
	HubURL       string        `json:"hub_url"`
	Secret       string        `json:"secret"`
	SecretFile   string        `json:"secret_file"`
	Name         string        `json:"name"`
	AgentVersion string        `json:"agent_version"`
	HerdrEnabled bool          `json:"herdr_enabled"`
	HerdrBin     string        `json:"herdr_bin"`
	HerdrSession string        `json:"herdr_session"`
	StaticAgents []StaticAgent `json:"static_agents"`
	// DirectDrivers selects the store-reading drivers (claude, codex,
	// pi, hermes). nil (the key absent) means the default set; an
	// empty list means none. Whatever herdr reports wins either way —
	// collect drops direct findings for harnesses herdr already
	// covers, so enabling both never double-reports an agent.
	DirectDrivers []string `json:"direct_drivers"`
}

func LoadConfig(path string) (Config, error) {
	cfg := Config{
		HubURL:       "http://127.0.0.1:8765",
		AgentVersion: version,
		HerdrEnabled: true,
		HerdrBin:     "herdr",
	}
	if path != "" {
		b, err := os.ReadFile(path)
		if err != nil {
			return cfg, err
		}
		if err := json.Unmarshal(b, &cfg); err != nil {
			return cfg, err
		}
	}
	// Environment wins, so secrets never have to sit in a file.
	if v := os.Getenv("RELAY_HUB_URL"); v != "" {
		cfg.HubURL = v
	}
	if v := os.Getenv("RELAY_HOST_SECRET"); v != "" {
		cfg.Secret = v
	}
	// A secret file beats an env var for unit files: nothing shows it
	// in `systemctl show` or `ps`.
	if v := os.Getenv("RELAY_HOST_SECRET_FILE"); v != "" {
		b, err := os.ReadFile(v)
		if err != nil {
			return cfg, err
		}
		cfg.Secret = strings.TrimSpace(string(b))
	}
	// The installer's path: config-keyed, so service environments that
	// can't set env vars (Windows scheduled tasks) still find the
	// secret. Env still wins when present.
	if cfg.Secret == "" && cfg.SecretFile != "" {
		b, err := os.ReadFile(cfg.SecretFile)
		if err != nil {
			return cfg, err
		}
		cfg.Secret = strings.TrimSpace(string(b))
	}
	if v := os.Getenv("RELAY_HOST_NAME"); v != "" {
		cfg.Name = v
	}
	if v := os.Getenv("HERDR_SESSION"); v != "" {
		cfg.HerdrSession = v
	}
	// The example config ships "agent_version": "" — an unmarshal of
	// that blanks the ldflags-stamped default above, and the hub then
	// shows an empty version. Re-default after unmarshal.
	if cfg.AgentVersion == "" {
		cfg.AgentVersion = version
	}
	if cfg.Name == "" {
		h, err := os.Hostname()
		if err != nil {
			return cfg, err
		}
		cfg.Name = h
	}
	return cfg, nil
}
