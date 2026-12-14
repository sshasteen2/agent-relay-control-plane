package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"runtime"
	"strings"
	"time"
)

// ProtocolVersion matches the hub draft (PR #5), which speaks v0 as a
// placeholder. The spec will settle on v1; bump here, in
// protocol_test.go, and in the hub together when it merges.
const ProtocolVersion = 0

type Client struct {
	hubURL   string
	secret   string
	agentVer string
	http     *http.Client
}

func NewClient(cfg Config) *Client {
	return &Client{
		hubURL:   strings.TrimRight(cfg.HubURL, "/"),
		secret:   cfg.Secret,
		agentVer: cfg.AgentVersion,
		http:     &http.Client{Timeout: 20 * time.Second},
	}
}

type RegisterReply struct {
	Registered            string `json:"registered"`
	HeartbeatEverySeconds int    `json:"heartbeat_every_seconds"`
	StaleAfterSeconds     int    `json:"stale_after_seconds"`
}

func (c *Client) Register() (RegisterReply, error) {
	var reply RegisterReply
	raw, err := c.post("host_register", map[string]any{
		"v":             ProtocolVersion,
		"platform":      runtime.GOOS,
		"agent_version": c.agentVer,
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
	if reply.Registered == "" {
		return reply, fmt.Errorf("register reply missing 'registered'")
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
// Bearer header (spec §2: URL secrets leak into logs). A reply of
// {"error": "..."} — the hub's shape for every refusal — becomes a Go
// error.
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
		return nil, fmt.Errorf("%s: HTTP %d, undecodable reply: %w", call, resp.StatusCode, err)
	}
	if msg, ok := out["error"].(string); ok {
		return out, fmt.Errorf("%s: %s", call, msg)
	}
	if resp.StatusCode >= 400 {
		return out, fmt.Errorf("%s: HTTP %d", call, resp.StatusCode)
	}
	return out, nil
}
