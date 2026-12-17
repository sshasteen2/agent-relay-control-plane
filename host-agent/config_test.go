package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestLoadConfigSecretFile(t *testing.T) {
	home := t.TempDir()
	secret := filepath.Join(home, "secret")
	if err := os.WriteFile(secret, []byte("tok-123\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(home, "cfg.json")
	// Marshal, don't interpolate: on Windows the temp path contains
	// backslashes that would break hand-built JSON ("C:\Users" → \U).
	write := func(cfg map[string]string) {
		t.Helper()
		b, err := json.Marshal(cfg)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, b, 0o644); err != nil {
			t.Fatal(err)
		}
	}

	write(map[string]string{"hub_url": "http://hub:8765", "secret_file": secret})
	cfg, err := LoadConfig(path)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if cfg.Secret != "tok-123" {
		t.Fatalf("secret from secret_file = %q, want tok-123", cfg.Secret)
	}

	// The env var still wins when present, without touching the file.
	t.Setenv("RELAY_HOST_SECRET", "env-wins")
	cfg, err = LoadConfig(path)
	if err != nil {
		t.Fatalf("load with env: %v", err)
	}
	if cfg.Secret != "env-wins" {
		t.Fatalf("env secret should win, got %q", cfg.Secret)
	}

	// A missing secret_file errors clearly instead of failing later
	// with "no invite secret" — with no env secret in play.
	t.Setenv("RELAY_HOST_SECRET", "")
	write(map[string]string{"hub_url": "http://hub:8765",
		"secret_file": filepath.Join(home, "nope")})
	if _, err := LoadConfig(path); err == nil {
		t.Fatal("missing secret_file should error at load")
	}

	// The example config ships "agent_version": "" — it must not
	// blank the ldflags-stamped version the hub displays.
	write(map[string]string{"hub_url": "http://hub:8765", "secret_file": secret,
		"agent_version": ""})
	cfg, err = LoadConfig(path)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if cfg.AgentVersion == "" {
		t.Fatal("empty agent_version in config must re-default to the stamped version")
	}
}
