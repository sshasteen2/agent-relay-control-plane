// relay-host: the control plane's host agent, hub side contract v0.
//
// Visibility only (issue #3): register with the hub, then report every
// agent this machine can see, once per heartbeat. No control verbs.
// Shapes match the hub draft (PR #5) and are provisional until the
// spec (docs/host-agent-protocol.md, #2) merges; everything hub-shaped
// lives in protocol.go so the version bump is one file.
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const version = "0.1.0"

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

	client := NewClient(cfg)
	drivers := BuildDrivers(cfg)
	log.Info("starting", "host", cfg.Name, "hub", cfg.HubURL, "drivers", driverNames(drivers))

	// Register, with patience: the hub may not be up yet.
	var reply RegisterReply
	deadline := time.Now().Add(10 * time.Minute)
	for {
		reply, err = client.Register()
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			log.Error("register failed", "err", err)
			os.Exit(1)
		}
		log.Warn("register failed; retrying in 15s", "err", err)
		time.Sleep(15 * time.Second)
	}
	log.Info("registered",
		"registered_as", reply.Registered,
		"heartbeat_every_s", reply.HeartbeatEverySeconds,
		"stale_after_s", reply.StaleAfterSeconds)

	interval := time.Duration(reply.HeartbeatEverySeconds) * time.Second
	if interval <= 0 {
		interval = 30 * time.Second
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	send := func() {
		agents := collect(drivers, log)
		if err := client.Heartbeat(agents); err != nil {
			log.Warn("heartbeat failed", "err", err)
		} else {
			log.Info("heartbeat sent", "agents", len(agents))
		}
	}

	send()
	if *once {
		return
	}

	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			log.Info("shutting down")
			return
		case <-ticker.C:
			send()
		}
	}
}

func collect(drivers []Driver, log *slog.Logger) []Agent {
	var out []Agent
	for _, d := range drivers {
		agents, err := d.Agents()
		if err != nil {
			log.Warn("driver", "driver", d.Name(), "err", err)
			continue
		}
		out = append(out, agents...)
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
