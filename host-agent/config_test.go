package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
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

func TestLoadConfigFileEncodings(t *testing.T) {
	home := t.TempDir()
	secret := filepath.Join(home, "secret")
	path := filepath.Join(home, "cfg.json")
	cfgBytes, err := json.Marshal(map[string]string{"hub_url": "http://hub:8765", "secret_file": secret})
	if err != nil {
		t.Fatal(err)
	}
	bom := []byte{0xEF, 0xBB, 0xBF}
	withBOM := func(b []byte) []byte { return append(append([]byte{}, bom...), b...) }
	utf16le := func(s string) []byte { // PowerShell 5.1's `>` redirection and Out-File default
		b := []byte{0xFF, 0xFE}
		for _, r := range s { // ASCII input only
			b = append(b, byte(r), 0)
		}
		return b
	}
	write := func(p string, b []byte) {
		t.Helper()
		if err := os.WriteFile(p, b, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	loadErr := func() error {
		t.Helper()
		_, err := LoadConfig(path)
		return err
	}

	// What PowerShell 5.1's Set-Content -Encoding UTF8 leaves in both
	// files: a BOM and CRLF. Both load clean.
	write(secret, withBOM([]byte("tok-123\r\n")))
	write(path, withBOM(cfgBytes))
	cfg, err := LoadConfig(path)
	if err != nil {
		t.Fatalf("a BOM in both files should load, got %v", err)
	}
	if cfg.Secret != "tok-123" {
		t.Fatalf("secret = %q, want tok-123", cfg.Secret)
	}

	// UTF-16 is refused by name, per file, instead of as
	// "invalid character 'ÿ'" or as a secret that never authenticates.
	write(secret, utf16le("tok-123\r\n"))
	if err := loadErr(); err == nil || !strings.Contains(err.Error(), "UTF-16") {
		t.Fatalf("a UTF-16 secret file should be refused by name, got %v", err)
	}
	write(secret, []byte("tok-123\n"))
	write(path, utf16le(string(cfgBytes)))
	if err := loadErr(); err == nil || !strings.Contains(err.Error(), "UTF-16") {
		t.Fatalf("a UTF-16 config should be refused by name, got %v", err)
	}

	// Any other unusable secret fails at load too, naming the character
	// rather than the secret. UTF-16 bytes without their marker are one;
	// a printable secret with one control character is the other, and it
	// is the one the no-echo check can catch: a leak would contain
	// "tok-123", which "t\x00o\x00k" never spells.
	write(path, withBOM(cfgBytes))
	write(secret, []byte("t\x00o\x00k"))
	if err := loadErr(); err == nil || !strings.Contains(err.Error(), "non-ASCII or control") {
		t.Fatalf("a secret with control characters should fail at load, got %v", err)
	}
	write(secret, []byte("tok-123\x01"))
	err = loadErr()
	if err == nil || !strings.Contains(err.Error(), "non-ASCII or control") {
		t.Fatalf("a printable secret with a control character should fail at load, got %v", err)
	}
	if strings.Contains(err.Error(), "tok-123") {
		t.Fatalf("the error should not echo the secret: %v", err)
	}

	// The same rules hold for the other two sources.
	write(secret, withBOM([]byte("tok-123\n")))
	t.Setenv("RELAY_HOST_SECRET_FILE", secret)
	cfg, err = LoadConfig(path)
	if err != nil || cfg.Secret != "tok-123" {
		t.Fatalf("RELAY_HOST_SECRET_FILE with a BOM: secret=%q err=%v", cfg.Secret, err)
	}
	t.Setenv("RELAY_HOST_SECRET_FILE", "")
	t.Setenv("RELAY_HOST_SECRET", "\ufefftok-123") // e.g. $(cat secret) of a BOM'd file
	cfg, err = LoadConfig(path)
	if err != nil || cfg.Secret != "tok-123" {
		t.Fatalf("env secret with a leading BOM: secret=%q err=%v", cfg.Secret, err)
	}
	t.Setenv("RELAY_HOST_SECRET", "tok\u00e9")
	if err := loadErr(); err == nil || !strings.Contains(err.Error(), "non-ASCII or control") {
		t.Fatalf("a non-ASCII env secret should fail at load, got %v", err)
	}
}

func TestLoadConfigRefusesPlaceholder(t *testing.T) {
	home := t.TempDir()
	secret := filepath.Join(home, "secret")
	path := filepath.Join(home, "cfg.json")
	cfgBytes, err := json.Marshal(map[string]string{"hub_url": "http://hub:8765", "secret_file": secret})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, cfgBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	// The literal, not the constant: this pins the string the installers
	// actually write, as a human who never edited the file would have it.
	if err := os.WriteFile(secret, []byte("paste-the-host-invite-secret-here\r\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, err = LoadConfig(path)
	if err == nil || !strings.Contains(err.Error(), "installer's placeholder") {
		t.Fatalf("the unreplaced placeholder should fail at load, got %v", err)
	}
	t.Setenv("RELAY_HOST_SECRET", "paste-the-host-invite-secret-here")
	if _, err := LoadConfig(path); err == nil || !strings.Contains(err.Error(), "installer's placeholder") {
		t.Fatalf("the placeholder via env should fail at load too, got %v", err)
	}
	t.Setenv("RELAY_HOST_SECRET", "")
	// Both installers must keep writing exactly this string, or the check
	// above stops matching what a human actually finds in the file.
	for _, inst := range []string{"install.sh", "install.ps1"} {
		src, err := os.ReadFile(inst)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(src), "paste-the-host-invite-secret-here") {
			t.Fatalf("%s no longer writes the placeholder LoadConfig refuses", inst)
		}
	}
}
