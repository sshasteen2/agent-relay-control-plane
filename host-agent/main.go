// relay-host: the control plane's host agent, hub side contract v1.
//
// Visibility only (issue #3): register with the hub, then report every
// agent this machine can see, once per heartbeat. No control verbs.
// Shapes match the hub draft (PR #5) and are provisional until the
// v1 cutover; everything hub-shaped lives in protocol.go so the
// version bump is one file. The contract spec is
// docs/host-agent-protocol.md.
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

// version is stamped at release build time via
// -ldflags "-X main.version=vX.Y.Z"; a plain `go build` says dev.
var version = "dev"

// heartbeatLoop exit codes.
const (
	exitOK               = 0  // heartbeats done (also the clean-shutdown code)
	exitFailed           = 1  // -once: register ok but the heartbeat was refused
	exitAuth             = 77 // hub rejected our invite (sysexits EX_NOPERM): restarting can't help, so the unit stays down until re-invite
	exitLostRegistration = 3  // hub lost our registration: re-register
)

func main() {
	cfgPath := flag.String("config", "", "path to config JSON (optional)")
	once := flag.Bool("once", false, "register, send one heartbeat, exit (testing/CI)")
	showVersion := flag.Bool("version", false, "print version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Println("relay-host", version)
		return
	}

	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	cfg, err := LoadConfig(*cfgPath)
	if err != nil {
		log.Error("config", "err", err)
		os.Exit(1)
	}
	if cfg.Secret == "" {
		log.Error("no invite secret: set secret in config or RELAY_HOST_SECRET")
		os.Exit(1)
	}
	if err := ValidateStaticAgents(cfg); err != nil {
		log.Error("static_agents", "err", err)
		os.Exit(1)
	}
	for _, name := range cfg.DirectDrivers {
		if _, ok := jsonlStores[name]; !ok && name != "hermes" {
			log.Warn("unknown direct driver name scans nothing — valid: claude, codex, pi, hermes",
				"driver", name)
		}
	}

	client := NewClient(cfg)
	drivers := BuildDrivers(cfg)
	lastKnown := map[string][]Agent{}
	log.Info("starting", "host", cfg.Name, "hub", cfg.HubURL, "drivers", driverNames(drivers))

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	for {
		reply, err := registerWithRetry(ctx, client, driverNames(drivers), log)
		if err != nil {
			if IsAuthError(err) {
				log.Error("hub rejected our invite; exiting 77 so the unit stays down. "+
					"Re-invite this host, refresh the secret file, then "+
					"run: systemctl --user restart relay-host", "err", err)
				os.Exit(exitAuth)
			}
			log.Error("register failed fatally", "err", err)
			os.Exit(1)
		}
		log.Info("registered",
			"registered_as", reply.Registered,
			"heartbeat_every_s", reply.HeartbeatEverySeconds,
			"stale_after_s", reply.StaleAfterSeconds)

		code := heartbeatLoop(ctx, client, drivers, lastKnown, log, reply, *once)
		if *once {
			os.Exit(code)
		}
		switch code {
		case exitOK:
			log.Info("shutting down")
			return
		case exitAuth:
			log.Error("hub rejected our invite; exiting 77 so the unit stays down. " +
				"Re-invite this host, refresh the secret file, then " +
				"run: systemctl --user restart relay-host")
			os.Exit(exitAuth)
		case exitLostRegistration:
			log.Warn("hub lost our registration; re-registering")
		}
	}
}

func registerWithRetry(ctx context.Context, client *Client, drivers []string,
	log *slog.Logger) (RegisterReply, error) {
	deadline := time.Now().Add(10 * time.Minute)
	for {
		reply, err := client.Register(drivers)
		if err == nil {
			return reply, nil
		}
		// A reachable hub that REFUSES registration never heals by
		// waiting — missing, revoked, or wrong-kind invite — so fail
		// immediately with the hub's reason. Only transport trouble
		// (hub down, network) is worth retrying.
		if hubErr(err) != nil || IsAuthError(err) {
			return RegisterReply{}, err
		}
		if time.Now().After(deadline) {
			return RegisterReply{}, err
		}
		if ctx.Err() != nil {
			return RegisterReply{}, ctx.Err()
		}
		log.Warn("register failed; retrying in 15s", "err", err)
		sleepCtx(ctx, 15*time.Second)
	}
}

func heartbeatLoop(ctx context.Context, client *Client, drivers []Driver,
	lastKnown map[string][]Agent, log *slog.Logger, reply RegisterReply, once bool) int {

	interval := time.Duration(reply.HeartbeatEverySeconds) * time.Second
	if interval <= 0 {
		interval = 30 * time.Second
	}

	send := func() error {
		agents := collect(drivers, lastKnown, log)
		err := client.Heartbeat(agents)
		if err != nil {
			log.Warn("heartbeat failed", "err", err)
		} else {
			log.Info("heartbeat sent", "agents", len(agents))
		}
		return err
	}

	if err := send(); err != nil && once {
		return exitFailed
	}
	if once {
		return exitOK
	}

	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return exitOK
		case <-ticker.C:
			if err := send(); err != nil {
				if IsAuthError(err) {
					return exitAuth
				}
				if IsNotRegistered(err) {
					return exitLostRegistration
				}
			}
		}
	}
}

func sleepCtx(ctx context.Context, d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
	case <-t.C:
	}
}

// collect runs every driver and merges their agents into one list with
// unique names. A first pass gathers results: herdr's harnesses own
// those agents on this machine (the ownership rule — the direct
// driver drops any agent of a harness herdr reported, and keeps
// owning them even while herdr is down, by way of herdr's last known
// list), so the same session can't show up twice under two names.
// When a driver fails, its last known agents (the renamed versions
// that were actually reported) are re-reported as dropped — through
// the same name claim, so a lost driver's names still hold their spot
// against other drivers — and marked "<driver> unavailable" so the hub
// alerts instead of them vanishing silently from the view.
func collect(drivers []Driver, lastKnown map[string][]Agent, log *slog.Logger) []Agent {
	got := map[string][]Agent{}
	failed := map[string]bool{}
	owned := map[string]bool{}
	for _, d := range drivers {
		agents, err := d.Agents()
		if err != nil {
			log.Warn("driver", "driver", d.Name(), "err", err)
			failed[d.Name()] = true
			continue
		}
		if d.Name() == "herdr" {
			for _, a := range agents {
				owned[strings.ToLower(a.Harness)] = true
			}
		}
		got[d.Name()] = agents
	}
	if failed["herdr"] {
		for _, a := range lastKnown["herdr"] {
			owned[strings.ToLower(a.Harness)] = true
		}
	}

	var out []Agent
	seen := map[string]string{} // agent name -> driver that claimed it
	claim := func(a Agent, driver string) (Agent, bool) {
		if first, clash := seen[a.Agent]; clash {
			cand := a.Agent
			if a.Detail != "" {
				cand = a.Agent + "@" + a.Detail
			}
			if seen[cand] != "" {
				cand = a.Agent + "@" + driver
			}
			if seen[cand] != "" {
				log.Warn("duplicate agent dropped from heartbeat",
					"name", a.Agent, "driver", driver, "first_from", first)
				return Agent{}, false
			}
			a.Agent = cand
		}
		seen[a.Agent] = driver
		return a, true
	}
	for _, d := range drivers {
		if failed[d.Name()] {
			for _, a := range lastKnown[d.Name()] {
				// Ownership still binds a failed direct driver: herdr
				// may have recovered and claimed that harness in this
				// same heartbeat, and re-claiming the old direct name
				// alongside it would refuse the whole report. herdr's
				// own dropped rows are exempt — they seeded owned
				// themselves, and they are how a herdr outage stays
				// visible.
				if d.Name() != "herdr" && owned[strings.ToLower(a.Harness)] {
					continue
				}
				if claimed, ok := claim(a, d.Name()); ok {
					claimed.State = "dropped"
					claimed.Detail = d.Name() + " unavailable"
					out = append(out, claimed)
				}
			}
			continue
		}
		agents := got[d.Name()]
		if d.Name() == "direct" {
			kept := make([]Agent, 0, len(agents))
			for _, a := range agents {
				if !owned[strings.ToLower(a.Harness)] {
					kept = append(kept, a)
				}
			}
			agents = kept
		}
		reported := make([]Agent, 0, len(agents))
		for _, a := range agents {
			claimed, ok := claim(a, d.Name())
			if !ok {
				continue
			}
			reported = append(reported, claimed)
			out = append(out, claimed)
		}
		// Store what we actually reported (renamed), not the raw list.
		lastKnown[d.Name()] = reported
	}
	return out
}

func driverNames(ds []Driver) []string {
	names := make([]string, len(ds))
	for i, d := range ds {
		names[i] = d.Name()
	}
	return names
}
