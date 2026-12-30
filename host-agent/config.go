package main

import (
	"bytes"
	"encoding/json"
	"fmt"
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
		b, err := readFileText(path)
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
		s, err := readSecretFile(v)
		if err != nil {
			return cfg, err
		}
		cfg.Secret = s
	}
	// The installer's path: config-keyed, so service environments that
	// can't set env vars (Windows scheduled tasks) still find the
	// secret. Env still wins when present.
	if cfg.Secret == "" && cfg.SecretFile != "" {
		s, err := readSecretFile(cfg.SecretFile)
		if err != nil {
			return cfg, err
		}
		cfg.Secret = s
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
	// Whichever source it came from, a secret that could never be an
	// invite fails here — at load, with the reason — rather than leaving
	// as a bad token.
	if cfg.Secret != "" {
		s, err := cleanSecret(cfg.Secret)
		if err != nil {
			return cfg, err
		}
		cfg.Secret = s
	}
	return cfg, nil
}

// Encoding markers a hand-edited file can carry. The hub reads its text
// files as utf-8-sig, so the host agent is as forgiving about a UTF-8 BOM
// and as clear as it can be about anything else.
var (
	utf8BOM = []byte{0xEF, 0xBB, 0xBF}
	utf16LE = []byte{0xFF, 0xFE}
	utf16BE = []byte{0xFE, 0xFF}
)

// readFileText reads a UTF-8 text file (the config, the secret) and drops
// a leading BOM — what PowerShell 5.1's Set-Content -Encoding UTF8 writes,
// as did Notepad before Windows 10 1903. UTF-16, PowerShell 5.1's default
// for `>` redirection and Out-File, is refused by name: json.Unmarshal
// would only say "invalid character 'ÿ'".
func readFileText(path string) ([]byte, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if bytes.HasPrefix(b, utf16LE) || bytes.HasPrefix(b, utf16BE) {
		return nil, fmt.Errorf("%s is UTF-16; save it as UTF-8", path)
	}
	return bytes.TrimPrefix(b, utf8BOM), nil
}

// readSecretFile returns the invite secret from a file, checked by cleanSecret.
func readSecretFile(path string) (string, error) {
	b, err := readFileText(path)
	if err != nil {
		return "", err
	}
	s, err := cleanSecret(string(b))
	if err != nil {
		return "", fmt.Errorf("secret file %s: %w", path, err)
	}
	return s, nil
}

// installerPlaceholder is what install.sh and install.ps1 write into the
// secret file for the human to replace. It is printable ASCII, so only a
// check for the exact value catches a human who never did; the tests pin
// the string in both installers so this cannot go stale.
const installerPlaceholder = "paste-the-host-invite-secret-here"

// cleanSecret trims whitespace and a leading U+FEFF (the same marker, when
// it arrives through $(cat file) in an env var), refuses the installer's
// placeholder, and refuses anything but printable ASCII. Invite secrets
// are URL-safe base64, so a real one never trips this; a file saved in
// another encoding does, and fails here with the cause instead of leaving
// as a bad token — the hub would answer 401 (exit 77, "re-invite this
// host"), or an invalid header would keep the register loop retrying as
// if the hub were down.
func cleanSecret(s string) (string, error) {
	s = strings.TrimSpace(s)
	s = strings.TrimSpace(strings.TrimPrefix(s, "\ufeff"))
	if s == installerPlaceholder {
		return "", fmt.Errorf("secret is still the installer's placeholder; paste the host invite from the hub (relay invite <host> --host)")
	}
	for _, r := range s {
		if r < 0x21 || r > 0x7E {
			return "", fmt.Errorf("secret has a non-ASCII or control character %q; save it as UTF-8", r)
		}
	}
	return s, nil
}
