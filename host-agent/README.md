# relay-host — the host agent (v1, visibility only)

The control plane's per-machine daemon ([issue #3](https://github.com/sshasteen2/agent-relay-control-plane/issues/3)).
It registers with the hub under its own host invite, then reports every
agent it can see on this machine, once per heartbeat. It sends no
commands and accepts none — v1 is view-only, per
[`docs/decisions.md`](../docs/decisions.md).

Contract: [`docs/host-agent-protocol.md`](../docs/host-agent-protocol.md).
This build speaks protocol v1; the hub still accepts v0, so
not-yet-upgraded host agents keep working (spec section 8).

## Install

Releases are built by hand:
`.github/workflows/host-agent-release.yml` → *Run workflow*. The default
run builds `linux-amd64`, `linux-arm64` and `windows-amd64` packages
plus `checksums.txt` and uploads them as workflow artifacts; uncheck
*dry run* to also tag and publish them as a GitHub release. Each
package carries its installer.

Linux (no sudo; installs to `~/.local/bin`, a `systemd --user` unit,
and a config skeleton):

    tar xzf relay-host-*-linux-*.tar.gz && cd relay-host-*-linux-*/
    ./install.sh   # prompts for the hub address and a host name

Windows (no admin; installs to `%LOCALAPPDATA%\Programs\relay-host`
and a hidden logon Scheduled Task — no execution-time limit, runs on
battery):

    Expand-Archive relay-host-*-windows-amd64.zip
    cd relay-host-*-windows-amd64
    powershell -ExecutionPolicy Bypass -File .\install.ps1

(The zip is flat, so however you extract it there is exactly one
folder to `cd` into; the linux `cd` carries a trailing slash so the
glob matches the extracted directory, not the `.tar.gz` beside it.)

Both installers prompt for the hub address and a host name, record
the secret's path in the config (`secret_file` — so neither the
systemd unit's environment nor the scheduled task has to carry it),
and write a placeholder there. Replace the placeholder with the
secret from the hub machine (`relay invite <host-name> --host`),
then run the start command the installer printed. A real Windows
service (svc harness) is future work; the logon task is the boring
80% and needs no elevation.

## Build

    go build -o relay-host .

No dependencies outside the Go standard library — the binary is static.
Release builds stamp the version:
`go build -ldflags "-X main.version=vX.Y.Z"`; a plain build says `dev`.

## Run

1. On the hub machine, make a host invite:
   `relay invite <host-name> --host`
2. On this machine, give the binary the secret (env `RELAY_HOST_SECRET`,
   or `RELAY_HOST_SECRET_FILE` pointing at a file, or `secret` in the
   config) and a config if you want non-defaults:

   ```json
   {
     "hub_url": "http://127.0.0.1:8765",
     "herdr_enabled": true,
     "herdr_bin": "herdr",
     "herdr_session": "",
     "static_agents": []
   }
   ```

3. `./relay-host -config host-agent.json`

Flags: `-once` (register, one heartbeat, exit — used by tests/CI),
`-version`. Config keys are overridden by `RELAY_HUB_URL`,
`RELAY_HOST_SECRET`, `RELAY_HOST_SECRET_FILE`, `RELAY_HOST_NAME`,
`HERDR_SESSION`.

The config and the secret file are read as UTF-8. A leading UTF-8 BOM
(what PowerShell 5.1's `Set-Content -Encoding UTF8` writes) is ignored.
UTF-16 (PowerShell 5.1's `>` redirection and `Out-File` default) is
refused at startup with a message saying so — as is a secret containing
anything but printable ASCII, or the installer's placeholder left in the
secret file — so a file saved in the wrong encoding fails at load instead
of as a rejected invite (exit 77).

## What it reports

- **herdr driver** (default on): `herdr agent list` — herdr already
  detects agents and their state (`working` / `idle` / `blocked` / ...);
  we read its JSON and never touch terminal output. Set
  `herdr_session` (or `HERDR_SESSION`) to point at a named session.
- **static agents**: declared in config for things no driver can see
  (cloud apps, `external` tooling). State is whatever you declare.
- Anything unmappable normalizes to `unknown`; a driver error is logged
  and the heartbeat still goes out with what the other drivers saw.

## Discovery

Two kinds of drivers feed a heartbeat, and the direct store readers
mean the agent has something real to say on machines without herdr:

- **herdr** (when enabled) — structured state from a local herdr
  server, including TUI-level states like `blocked`.
- **direct** — reads each harness's own session store:
  claude `~/.claude/projects`, codex `~/.codex/sessions`,
  pi `~/.pi/agent/sessions` (jsonl), hermes `~/.hermes/state.db`
  (SQLite; the WAL's mtime is the activity signal). Sessions are
  named `harness@<short-id>` — disjoint from herdr's `name@pane`.

States are only what the store can prove. `working` means the store
was touched in the last 2 minutes. `idle` means quiet, but live
processes of that harness exist (Linux `/proc`, exact argv0/comm
match) — and the driver never calls more sessions idle than there are
live processes, newest first, because it can't tie a quiet file to a
specific process. On Windows and macOS there is no process table, so
only `working` is provable and quiet sessions are unreported. So are
quiet sessions with no live process anywhere: a dead session is not
an agent. Process matching is by name only (argv0 basename or kernel
comm), and only counts processes owned by this user — so an unrelated
binary that happens to be named `claude` or `pi` can back an idle
claim, never another user's processes; herdr remains the
authoritative driver where it is installed. Never `blocked` — that
needs the TUI, which is herdr's job.
Detail is left empty: the encoded project directory would leak the
working directory to every agent that can read the status view, and
Claude subagent transcripts (`subagents/`) don't count as agents.

Ownership is per harness at merge time: whatever herdr reports, the
direct driver drops — including while herdr is down (its last known
list keeps the claim), so the same session can never appear twice
under two names. A herdr-enabled machine therefore gains only what
herdr doesn't manage — a desktop hermes, for example.

`direct_drivers` in the config selects the harnesses; the key absent
means all four, an empty list means none. Defaults are off-when-herdr-
covers-it at runtime, so the installers need no per-platform config.

## Keep it running

As the user, never as a system service (harnesses need your
environment):

- **Linux**: `relay-host.service` in this folder →
  `~/.config/systemd/user/`, then
  `systemctl --user enable --now relay-host` and
  `loginctl enable-linger`.
- **Windows**: Task Scheduler → "Run at logon", pointing at
  `relay-host.exe -config C:\path\to\host-agent.json`. A true Windows
  service (Session 0) is deliberately not the default: harness CLIs
  need your profile's environment.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success (including a completed `-once` run) |
| 1 | run failure: config error, or a `-once` heartbeat that the hub refused |
| 2 | crash or bad flags (Go panic, `flag.Parse`) — restartable |
| 77 | the hub rejected our invite as revoked or unknown |

Code 77 is sysexits `EX_NOPERM`: restarting can't fix a rejected
invite, so `relay-host.service` sets `RestartPreventExitStatus=77` and
the unit stays down — visibly — until the human fixes the cause,
refreshes the secret file, and restarts it. The hub rejects revoked
and unknown invites with 401, and wrong-kind invites (an agent invite
used on a host call) with 403 — both exit 77. Every other non-zero
exit is restartable, so a crash comes back on its own. The e2e
workflow (`.github/workflows/host-agent-e2e.yml`) asserts the 77 path
against a real hub.

## Tests

    go test ./...

The parser fixtures in `discovery_test.go` were captured live from
herdr 0.9.5.
