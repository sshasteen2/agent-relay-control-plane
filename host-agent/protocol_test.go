package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"
)

// A v1-speaking hub (post-cutover, PR #14): structured errors, reply
// mirrors the request's v, tier ceiling default and versions list.
func v1Hub(authName string) *httptest.Server {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		if r.Header.Get("Authorization") != "Bearer "+authName+"-secret" {
			w.WriteHeader(http.StatusUnauthorized)
			json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{
				"code": "unauthorized", "message": "Unknown or revoked invite token."}})
			return
		}
		if body["name"] != authName {
			w.WriteHeader(http.StatusForbidden)
			json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{
				"code": "unauthorized", "message": "name does not match the invite"}})
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{
			"v": 1, "registered": authName, "tier_ceiling": 1,
			"heartbeat_every_seconds": 30, "stale_after_seconds": 90,
			"versions": []int{0, 1}})
	})
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		if body["v"] != float64(1) {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{
				"code": "unsupported_version", "message": "hub speaks v0, v1",
				"versions": []int{0, 1}}})
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"v": 1, "ok": true,
			"next_heartbeat_in_seconds": 30})
	})
	return httptest.NewServer(mux)
}

func TestRegisterV1ParsesReplyAndSendsSpecFields(t *testing.T) {
	var regBody map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		json.NewDecoder(r.Body).Decode(&regBody)
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{
			"v": 1, "registered": "ci-host", "tier_ceiling": 1,
			"heartbeat_every_seconds": 30, "stale_after_seconds": 90,
			"versions": []int{0, 1}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s", Name: "ci-host", AgentVersion: "0.2.0"})
	reply, err := c.Register([]string{"herdr", "headless"})
	if err != nil {
		t.Fatalf("register: %v", err)
	}
	if reply.Registered != "ci-host" || reply.TierCeiling != 1 ||
		reply.HeartbeatEverySeconds != 30 || reply.StaleAfterSeconds != 90 || !reply.speaks(1) {
		t.Fatalf("reply %+v", reply)
	}
	if regBody["v"] != float64(ProtocolVersion) {
		t.Errorf("register v = %v", regBody["v"])
	}
	if regBody["name"] != "ci-host" || regBody["os"] != runtime.GOOS {
		t.Errorf("payload %v", regBody)
	}
	if _, ok := regBody["drivers"].([]any); !ok {
		t.Errorf("drivers should be a list, got %v", regBody["drivers"])
	}
	if _, ok := regBody["actions"].([]any); !ok {
		t.Errorf("actions should be a list, got %v", regBody["actions"])
	}
}

func TestVersionsWithoutV1IsFatal(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{
			"v": 0, "registered": "ci-host", "heartbeat_every_seconds": 30,
			"stale_after_seconds": 90, "versions": []int{0}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s", Name: "ci-host"})
	_, err := c.Register([]string{})
	if err == nil || !strings.Contains(err.Error(), "does not speak protocol v1") {
		t.Fatalf("want clear versions error, got %v", err)
	}
	if IsAuthError(err) {
		t.Error("a versions mismatch is not an auth error")
	}
}

func TestStructuredErrorParsing(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{
			"code": "unknown_host", "message": "register first"}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s"})
	err := c.Heartbeat(nil)
	if !IsNotRegistered(err) {
		t.Fatalf("want unknown_host classification, got %v", err)
	}
	he := hubErr(err)
	if he == nil || he.Code != "unknown_host" || he.Status != http.StatusBadRequest {
		t.Fatalf("HubError %+v", he)
	}
}

func TestFlatV0ErrorStillClassifiedByText(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]any{
			"error": "Host 'x' is not registered. Call host_register first."})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s"})
	err := c.Heartbeat(nil)
	if !IsNotRegistered(err) {
		t.Fatalf("v0 flat text should still classify as not-registered, got %v", err)
	}
}

func TestWrongKindIsAuthError(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{
			"code": "unauthorized", "message": "agent invite, not a host invite"}})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s", Name: "x"})
	if _, err := c.Register([]string{}); !IsAuthError(err) {
		t.Fatalf("403 wrong-kind should classify as auth error, got %v", err)
	}
}

func TestRegisterAndHeartbeatV1(t *testing.T) {
	srv := v1Hub("ci-host")
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "ci-host-secret",
		Name: "ci-host", AgentVersion: "0.2.0"})
	reply, err := c.Register([]string{"herdr"})
	if err != nil {
		t.Fatalf("register: %v", err)
	}
	if reply.Registered != "ci-host" || !reply.speaks(1) {
		t.Fatalf("reply %+v", reply)
	}
	if err := c.Heartbeat([]Agent{{Agent: "t1", Harness: "codex",
		State: "idle", Detail: "w1:p1"}}); err != nil {
		t.Fatalf("heartbeat: %v", err)
	}
}
