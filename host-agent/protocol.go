package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"runtime"
	"strings"
	"time"
)

// ProtocolVersion is what this host agent speaks: v1 since the cutover
// (hub PR #14). The hub still accepts v0 for not-yet-upgraded host
// agents (spec section 8).
const ProtocolVersion = 1

// HubError is a failed hub call: the HTTP status plus whatever error
// payload the hub sent — the flat {"error": "..."} v0 shape, or the v1
// structured {"error": {"code", "message", ...}} form.
type HubError struct {
	Call   string
	Status int
	Code   string
	Msg    string
}

func (e *HubError) Error() string {
	switch {
	case e.Code != "" && e.Msg != "":
		return fmt.Sprintf("%s: HTTP %d: %s: %s", e.Call, e.Status, e.Code, e.Msg)
	case e.Msg != "":
		return fmt.Sprintf("%s: HTTP %d: %s", e.Call, e.Status, e.Msg)
	}
	return fmt.Sprintf("%s: HTTP %d", e.Call, e.Status)
}

func hubErr(err error) *HubError {
	var he *HubError
	if errors.As(err, &he) {
		return he
	}
	return nil
}

// IsAuthError reports whether the hub rejected our invite (revoked,
// unknown, or wrong kind — 401/403). The caller exits 77 — fail
// visibly; restarting can't help until the human re-invites.
func IsAuthError(err error) bool {
	if he := hubErr(err); he != nil {
		return he.Status == http.StatusUnauthorized || he.Status == http.StatusForbidden
	}
	return false
}

// IsNotRegistered reports whether the hub no longer knows this host.
// v1 hubs say so with the unknown_host code; v0 hubs said it in the
// flat message text. The fix is to register again.
func IsNotRegistered(err error) bool {
	he := hubErr(err)
	if he == nil {
		return false
	}
	if he.Code == "unknown_host" {
		return true
	}
	return he.Status == http.StatusBadRequest &&
		strings.Contains(strings.ToLower(he.Msg), "not registered")
}

// Client talks to one hub with one invite identity.
type Client struct {
	hubURL   string
	secret   string
	name     string
	agentVer string
	http     *http.Client
}

func NewClient(cfg Config) *Client {
	return &Client{
		hubURL:   strings.TrimRight(cfg.HubURL, "/"),
		secret:   cfg.Secret,
		name:     cfg.Name,
		agentVer: cfg.AgentVersion,
		http:     &http.Client{Timeout: 20 * time.Second},
	}
}

type RegisterReply struct {
	Registered            string `json:"registered"`
	HeartbeatEverySeconds int    `json:"heartbeat_every_seconds"`
	StaleAfterSeconds     int    `json:"stale_after_seconds"`
	TierCeiling           int    `json:"tier_ceiling"`
	Versions              []int  `json:"versions"`
}

func (r RegisterReply) speaks(v int) bool {
	for _, n := range r.Versions {
		if n == v {
			return true
		}
	}
	return false
}

// Register announces this machine (spec section 3). The reply's
// versions list is what the hub speaks: if it doesn't include v1 the
// call fails with a clear error rather than limping along on guesses.
func (c *Client) Register(drivers []string) (RegisterReply, error) {
	var reply RegisterReply
	raw, err := c.post("host_register", map[string]any{
		"v":          ProtocolVersion,
		"name":       c.name,
		"os":         runtime.GOOS,
		"host_agent": c.agentVer,
		"drivers":    drivers,
		"actions":    []string{"status.get"},
	})
	if err != nil {
		return reply, err
	}
	reply.Registered, _ = raw["registered"].(string)
	if n, ok := raw["heartbeat_every_seconds"].(float64); ok {
		reply.HeartbeatEverySeconds = int(n)
	}
	if n, ok := raw["stale_after_seconds"].(float64); ok {
		reply.StaleAfterSeconds = int(n)
	}
	if n, ok := raw["tier_ceiling"].(float64); ok {
		reply.TierCeiling = int(n)
	}
	if list, ok := raw["versions"].([]any); ok {
		for _, v := range list {
			if n, ok := v.(float64); ok {
				reply.Versions = append(reply.Versions, int(n))
			}
		}
	}
	if reply.Registered == "" {
		return reply, fmt.Errorf("register reply missing 'registered'")
	}
	if !reply.speaks(ProtocolVersion) {
		return reply, &HubError{Call: "host_register", Status: 200,
			Code: "unsupported_version",
			Msg:  fmt.Sprintf("hub does not speak protocol v1 (its versions: %v)", reply.Versions)}
	}
	return reply, nil
}

func (c *Client) Heartbeat(agents []Agent) error {
	if agents == nil {
		agents = []Agent{}
	}
	_, err := c.post("host_heartbeat", map[string]any{
		"v":      ProtocolVersion,
		"agents": agents,
	})
	return err
}

// post sends one call to the hub. The invite secret travels as a
// Bearer header (spec §2: URL secrets leak into logs). Refusals become
// *HubError with the HTTP status intact, so callers can tell a revoked
// invite (401), a wrong-kind or name-mismatched invite (403), and a
// lost registration (400 unknown_host) from transport trouble.
func (c *Client) post(call string, payload map[string]any) (map[string]any, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest(http.MethodPost, c.hubURL+"/api/"+call, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+c.secret)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, &HubError{Call: call, Status: resp.StatusCode,
			Msg: fmt.Sprintf("undecodable reply: %v", err)}
	}
	he := &HubError{Call: call, Status: resp.StatusCode}
	switch ev := out["error"].(type) {
	case string: // v0 hub: flat error string
		he.Msg = ev
	case map[string]any: // v1 hub: structured error
		if s, ok := ev["code"].(string); ok {
			he.Code = s
		}
		if s, ok := ev["message"].(string); ok {
			he.Msg = s
		}
	}
	if he.Code != "" || he.Msg != "" {
		return out, he
	}
	if resp.StatusCode >= 400 {
		return out, he
	}
	return out, nil
}
