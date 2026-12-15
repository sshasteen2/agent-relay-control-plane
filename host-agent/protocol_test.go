package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRegisterAndHeartbeat(t *testing.T) {
	var gotRegPath, gotHBPath, gotAuth, gotCT string
	var regBody, hbBody map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		gotRegPath, gotAuth, gotCT = r.URL.Path, r.Header.Get("Authorization"), r.Header.Get("Content-Type")
		json.NewDecoder(r.Body).Decode(&regBody)
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{
			"v": 0, "registered": "testhost",
			"heartbeat_every_seconds": 30, "stale_after_seconds": 90,
		})
	})
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		gotHBPath = r.URL.Path
		json.NewDecoder(r.Body).Decode(&hbBody)
		json.NewEncoder(w).Encode(map[string]any{"v": 0, "ok": true, "next_heartbeat_in_seconds": 30})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s3cret", Name: "testhost", AgentVersion: "0.1.0"})
	reply, err := c.Register()
	if err != nil {
		t.Fatalf("register: %v", err)
	}
	if gotRegPath != "/api/host_register" {
		t.Errorf("register path %q", gotRegPath)
	}
	if gotAuth != "Bearer s3cret" {
		t.Errorf("auth %q, want Bearer header", gotAuth)
	}
	if gotCT != "application/json" {
		t.Errorf("content-type %q", gotCT)
	}
	if regBody["v"] != float64(ProtocolVersion) {
		t.Errorf("register v = %v", regBody["v"])
	}
	if reply.Registered != "testhost" || reply.HeartbeatEverySeconds != 30 || reply.StaleAfterSeconds != 90 {
		t.Fatalf("reply %+v", reply)
	}

	if err := c.Heartbeat([]Agent{{Agent: "t1", Harness: "codex", State: "idle", Detail: "w1:p1"}}); err != nil {
		t.Fatalf("heartbeat: %v", err)
	}
	if gotHBPath != "/api/host_heartbeat" {
		t.Errorf("heartbeat path %q", gotHBPath)
	}
	list, _ := hbBody["agents"].([]any)
	if len(list) != 1 {
		t.Fatalf("heartbeat agents %v", hbBody["agents"])
	}
	first, _ := list[0].(map[string]any)
	if first["agent"] != "t1" || first["state"] != "idle" {
		t.Errorf("agent payload %v", first)
	}
}

func TestErrorReplyBecomesError(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_register", func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{
			"error": "'x' has an agent invite, not a host invite. The human creates host invites with: relay invite x --host",
		})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s", Name: "x"})
	_, err := c.Register()
	if err == nil || !strings.Contains(err.Error(), "agent invite") {
		t.Fatalf("want hub refusal as error, got %v", err)
	}
}

func TestNilAgentsSendsEmptyList(t *testing.T) {
	var hbBody map[string]any
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		json.NewDecoder(r.Body).Decode(&hbBody)
		json.NewEncoder(w).Encode(map[string]any{"v": 0, "ok": true})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	c := NewClient(Config{HubURL: srv.URL, Secret: "s"})
	if err := c.Heartbeat(nil); err != nil {
		t.Fatalf("heartbeat: %v", err)
	}
	if _, ok := hbBody["agents"].([]any); !ok {
		t.Fatalf("agents should serialize as a list, got %v", hbBody["agents"])
	}
}

func TestAuthAndRegistrationClassification(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/host_heartbeat", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") == "Bearer revoked" {
			w.WriteHeader(http.StatusUnauthorized)
			json.NewEncoder(w).Encode(map[string]any{"error": "Unknown or revoked invite URL."})
			return
		}
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(map[string]any{
			"error": "host 'testhost' is not registered; register first"})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	revoked := NewClient(Config{HubURL: srv.URL, Secret: "revoked"})
	err := revoked.Heartbeat(nil)
	if !IsAuthError(err) {
		t.Fatalf("revoked secret should classify as auth error, got %v", err)
	}

	registered := NewClient(Config{HubURL: srv.URL, Secret: "valid"})
	err = registered.Heartbeat(nil)
	if !IsNotRegistered(err) {
		t.Fatalf("want not-registered classification, got %v", err)
	}
	if IsAuthError(err) {
		t.Error("a 400 must not classify as auth error")
	}
}
