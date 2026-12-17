package main

import (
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
	if err := os.WriteFile(path, []byte(
		`{"hub_url":"http://hub:8765","secret_file":"`+secret+`"}`), 0o644); err != nil {
		t.Fatal(err)
	}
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
	if err := os.WriteFile(path, []byte(
		`{"hub_url":"http://hub:8765","secret_file":"`+filepath.Join(home, "nope")+`"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadConfig(path); err == nil {
		t.Fatal("missing secret_file should error at load")
	}
}
