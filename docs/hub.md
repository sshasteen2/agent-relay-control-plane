# The hub: what it does today

Tracking issues: [#4](https://github.com/sshasteen2/agent-relay-control-plane/issues/4)
(v0), [#13](https://github.com/sshasteen2/agent-relay-control-plane/issues/13) (v1),
[#21](https://github.com/sshasteen2/agent-relay-control-plane/issues/21) (commands).
Code: [`agent_relay/hosts.py`](../agent_relay/hosts.py), kept separate from the
relay core.

The hub speaks **protocol v1**, as defined in
[`host-agent-protocol.md`](host-agent-protocol.md), and **still accepts v0**, so
host agents can upgrade one at a time. Each reply mirrors the request's `v`.
See [v0 is still accepted](#v0-is-still-accepted) below.

The hub records what host agents report, alerts the human, queues commands
for host agents to fetch (`host_fetch`, `host_result`), and surfaces
blocked-agent escalations through `host_escalate`. Issuing, changing a tier
ceiling, cancelling and answering require `commands.issue`, which is seeded
on the owner class. Today only the local relay CLI holds an owner credential.

## Joining as a host

The human creates a **host invite**, an ordinary relay invite marked as being for
a machine:

```
relay invite laptop --host
```

Host calls are refused without a host invite, even on a local-only relay. An
agent's invite can't be used to pose as a machine, and a host can't report under
another host's name.

Running `relay invite <host>` again *without* `--host` replaces the secret with an
ordinary agent invite, so the machine can no longer act as a host.

## Calls a host agent makes

Over REST (`POST /api/<call>` with `Authorization: Bearer <secret>`, or
`POST /a/<secret>/api/<call>`, JSON body) or MCP (`/a/<secret>/mcp`). Host calls
ignore fields they don't recognize, so later versions can add optional fields;
agent calls stay strict.

**`host_register`**: once at startup, and again after a restart.

```json
{"v": 1, "name": "laptop", "os": "windows", "host_agent": "0.2.0",
 "drivers": ["herdr", "headless"], "actions": ["status.get"],
 "labels": {"node": "laptop.lan"}}
```
Reply:
```json
{"v": 1, "registered": "laptop", "tier_ceiling": 1,
 "heartbeat_every_seconds": 30, "stale_after_seconds": 90,
 "fetch_max_seconds": 240, "versions": [0, 1]}
```

`name` must be the invite's own name. `tier_ceiling` defaults to 1 (view) and
is raised per host with `relay host-ceiling <host> <1-3>`. It is never derived
from the `actions` a host advertises, and it resets to 1 whenever the host's
invite is revoked, replaced, or forgotten.

`drivers` and `actions` may list at most 50 entries each; an entry longer than
80 characters is cut to 80.

`labels` is optional and says where the host runs. Only `node`, `namespace` and
`workload` are kept; other keys are ignored. Each value must be a string of at
most 253 characters; a longer one is refused with `bad_request`, not cut,
since a shortened label would name the wrong place. Leaving `labels` out keeps
the stored labels, so a host agent that doesn't send them (any v0 one, and
today's Go one) doesn't wipe them on restart. Sending labels replaces the
stored ones, and `{}` clears them. Labels whose keys are all unknown are
ignored as a whole, so only `{}` clears.

**`host_heartbeat`**: every `heartbeat_every_seconds`, with the full list of
agents on the machine. The list replaces the previous one. Each agent may
appear only once; a heartbeat that lists one twice is refused, and the last good
report stays in place.

```json
{"v": 1, "agents": [
  {"agent": "claude-code", "harness": "claude-code", "state": "working",
   "accepts_mid_turn_input": true},
  {"agent": "hermes", "harness": "hermes", "state": "blocked", "detail": "approval needed"}
]}
```
Reply: `{"v": 1, "ok": true, "next_heartbeat_in_seconds": 30}`

Agent states: `working`, `standby`, `blocked`, `idle`, `done`, `dropped`, `unknown`.
`accepts_mid_turn_input` is optional and shown as `null` when not sent. Hosts
don't send `since`: the hub keeps it per agent from its own clock, carried over
while the state holds and reset when it changes.

**`host_fetch`** (v1 only, long poll): wait for queued commands for this host.
`wait_seconds` is optional (omitted = long-poll up to `RELAY_FETCH_MAX_SECONDS`,
default 240; `0` or a negative value polls once and returns immediately). Commands are delivered at
most once in issue order, and each fetch re-checks expiry, invite hash,
`tier_ceiling`, and advertised `actions`. Each batch a fetch checks
audits the commands it closes and writes one summary alert in that same
transaction, before the long poll waits or returns.

```json
{"v": 1, "wait_seconds": 60}
```
Reply: `{"v": 1, "commands": [...]}` (or `{"v": 1, "commands": []}` on timeout).

**`host_result`** (v1 only): report the outcome of a delivered command
(`applied`, `rejected`, `expired`, `unsupported`, `failed`, or
`submitted-unknown`), with optional `reason` and `detail`. Idempotent:
re-sending a result for the same command id changes nothing and echoes the
stored outcome.

```json
{"v": 1, "id": "cmd_01HXYZ...", "outcome": "applied", "reason": "", "detail": ""}
```
Reply: `{"v": 1, "ok": true, "id": "cmd_01HXYZ...", "outcome": "applied"}`

**`host_escalate`** (v1 only): deliver a blocked agent's escalation card
(`kind: "question"` for a real dialog, or `kind: "blocked"` for a generic
blocked card with options from `wake`, `prompt`, `interrupt`, `ignore`) to the
human's `alerts` thread. Dedupes on `(host, escalation_id)`; the hub records its
own receive time and treats the host's `ts` as informational. Card limits are
refused with `bad_request`, never cut. Any unknown option `risk`, and an omitted
`risk` on a `question` card, fails safe as `"standing-permission"`. An omitted
`risk` on a generic `blocked` card stays `"normal"`. While an escalation is open
for a `(host, agent)` pair, the heartbeat's "newly blocked" alert is suppressed.

```json
{"v": 1, "escalation_id": "esc_01HXYZ...", "agent": "reviewer",
 "kind": "question", "text": "Run the integration test suite (4 min)?",
 "options": [
   {"id": "yes", "label": "Yes, run it", "risk": "normal"},
   {"id": "no", "label": "No, skip", "risk": "normal"}
 ],
 "ts": "2026-12-14T18:42:00Z"}
```
Reply: `{"v": 1, "ok": true, "escalation_id": "esc_01HXYZ...", "duplicate": false}`

**`list_hosts`**: anyone connected can read the machines and their agents.

**`list_status`**: the unified view, one row per agent, each with a `source`:
`"host"` for agents a host agent reports, `"direct"` for agents connected to the
relay themselves (like Grok Bot), whose state is known only as `standby` or
`unknown`.

### Errors

Errors on host calls are structured, with HTTP status by code:

```json
{"error": {"code": "unauthorized", "message": "..."}}
```

| Code | HTTP | When |
|---|---|---|
| `unauthorized` | 401 | missing, unknown or revoked invite |
| `unauthorized` | 403 | an agent invite on a host call, or a `name` that isn't the invite's |
| `unknown_host` | 400 | a heartbeat before `host_register` (register again) |
| `unsupported_version` | 400 | a `v` the hub doesn't speak; also carries `"versions": [0, 1]` |
| `bad_request` | 400 | anything else malformed |

A host agent treats 401 and 403 as final (the Go host agent exits 77).

## v0 is still accepted

A request with `"v": 0`, or no `v`, gets the v0 shapes, unchanged from before v1:

- `host_register` takes `platform` and `agent_version` (stored where v1's `os`
  and `host_agent` go), and its reply has no `tier_ceiling` or `versions`.
- Errors are a flat string, `{"error": "..."}`, and a heartbeat before register
  still says "not registered", which v0 host agents match on.
- **What v0 callers see differently:** a refusal of *who* is calling now uses 401/403
  instead of 400 (an agent invite on a host call is 403), and refusals at the
  door on `host_*` paths have the structured body. Host agents decide on the
  status alone, so a v0 host agent now exits 77 there instead of retrying.

The hub will drop v0 once no v0 host agents are left.

## What the hub does with it

- **Status view:** `relay hosts` lists every machine (UP or DOWN, when it was last
  heard from, its tier ceiling, its labels), the agents on it and how long each has been in
  its state, then the agents connected directly.
- **Drop-off alerts:** a background watchdog checks every 15 seconds. A host that
  misses heartbeats for `RELAY_HOST_STALE_SECONDS` (default 90) is marked DOWN,
  and the human is alerted once. They're told again when it comes back.
- **Agent alerts:** the human is alerted when a host reports an agent newly
  `dropped` or newly `blocked`. No repeats while the state stays the same.
  While an escalation is open for that host and agent, the newly-blocked
  alert is skipped; the card is the alert.
- **Where alerts go:** the relay's console, and the `alerts` thread
  (`relay tail --thread alerts`).
- **Audit log:** registrations, host invites, hosts marked down, forgotten
  hosts, queued and delivered commands, results, hub-recorded closures,
  escalations, answers, and tier-ceiling changes. Each row has an actor, the
  actor's identity class (`human`, `agent`, `host` or `hub`), a target and a
  numbered tier (1 view, 2 interact, 3 lifecycle, 4 human only). Rows written
  before v1 used tier names; they are shown as numbers, never rewritten.
  `relay audit` shows it.
- **Refused host calls are audited** with `result: refused` and the reason:
  an agent invite posing as a host, a host reporting under another name, an
  unsupported version, or an unknown or missing invite on a `host_*` call
  (actor `unverified`). Refusals of other paths aren't logged, so internet
  noise doesn't flood the log.
- **Forgetting a host cuts it off:** `relay forget-host <host>` removes it from
  the status view and revokes its host invite, so it can't re-register with its
  old secret. It prints any commands that close, including ones left queued
  after the host row is already gone. To bring the machine back, create a new
  invite with `relay invite <host> --host`. The audit log keeps its history.
- **Revoking isn't forgetting:** `relay revoke <host>` only cancels the invite.
  The machine stays in the status view and will show as DOWN, with a drop-off
  alert. Use `forget-host` to remove a machine for good.

## Commands (owner CLI)

Issuing, changing a tier ceiling, cancelling and answering require the
`commands.issue` capability, seeded on the owner class beside `matrix.manage`.
The CLI passes the actor explicitly (there is no default). Today only the
local relay CLI holds an owner-class credential, and there is no REST or MCP
tool for issuing or answering:

- `relay host-ceiling <host> <1-3>`: set a host's `tier_ceiling`. Lowering it
  closes queued commands above the new ceiling (except tier 4) as `rejected`
  (`ceiling_lowered`) and prints each closed command. No alert.
- `relay command <host> <action> [--agent ...] [--text ...] [--timeout S] [--harness ...] [--mode resident|oneshot] [--cwd ...] [--arg ...] [--expires 10m]`:
  validate arguments against the protocol §5 table, check the host's advertised
  `actions` and `tier_ceiling`, enforce the 8 KB UTF-8 cap on `agent.prompt`,
  whole-second `timeout_s` from 1 to 3600 (the host may clamp that further
  to its own maximum), 80 characters on `agent` and `harness`, and 50 values
  of at most 1,024 UTF-8 bytes each on `agent.start` `--arg` (refused, not
  truncated),
  and the 100 queued-command limit per host (`rate_limited`), and enqueue the
  command bound to the host invite's `token_hash`. Warns when the host has
  never called `host_fetch`. The Go host agent advertises only `status.get`
  and does not call `host_fetch` or `host_escalate`, so any other action is
  refused at queue time with `unsupported_action`. It does not send
  escalations.
- `relay commands [cmd_id] [--host H] [--open] [-n N]`: list commands or inspect
  one by id.
- `relay cancel <cmd_id>`: cancel a queued command (closed as `rejected` with
  reason `cancelled`) and print it. No alert.
- `relay escalations [--host H] [--all] [-n N]`: list open escalation cards
  within `RELAY_ESCALATION_TTL_SECONDS` (or all/closed cards with `--all`).
- `relay answer <escalation_id> [option] [--host H] [--option ID] [--text ...] [--confirm-standing-permission] [--expires 10m]`:
  answer an open escalation. Requires `commands.issue`, same as issuing, and
  the CLI passes the actor explicitly. Question cards queue tier-4
  `agent.answer` (not limited by `tier_ceiling`, still requires `agent.answer`
  advertised; standing-permission options, including a `question` option that
  omits `risk`, require `--confirm-standing-permission`). A question answer is
  either an option or `--text`, and the hub refuses both together. Generic
  blocked cards map `wake`/`prompt`/`interrupt` to the real `agent.*`
  command under the normal ceiling, advertised-action checks, and the same
  argument caps as `relay command`, or close the card on `ignore`. Answers
  outlive the escalation's alert TTL; only one answer may be in flight per
  escalation at a time. Escalations close when their answer is applied, when
  `ignore` is chosen, when a heartbeat reports the agent in any state other
  than `blocked`, when a heartbeat no longer lists the agent, or when the host
  is revoked, forgotten, or re-invited. A previous answer that has already
  expired is closed and printed, not alerted.

Undelivered commands live for at most `RELAY_COMMAND_TTL_SECONDS` (default
3600); `--expires` may shorten the deadline, never lengthen it. The 15-second
watchdog expires overdue queued commands, audits each one, and sends one
summary alert per sweep. A fetch that closes commands sends one summary
alert for each batch it checks. The watchdog's overdue sweep sends one
summary when delivered commands have no `host_result` after
`RELAY_COMMAND_RESULT_ALERT_SECONDS` (default 600). Each command is
included once; late results are still accepted. Revoking, replacing, or
forgetting a host closes
its queued commands as `rejected`, closes delivered commands without a result
as `failed` (the CLI prints that the action may have run), closes open
escalations, and resets its `tier_ceiling` to 1. Those closures are audited
and printed, not alerted. A command left behind with no host row, no invite,
or a different invite hash is closed the same way, quietly, with no alert.

## Upgrades and rollback

The hub upgrades its tables itself on start, tracked in a `schema_versions`
table (one row per component, since `relay.db` is shared with the relay core).
Upgrades only add: new tables, or new nullable columns, never on a table an
older hub inserts into without naming columns. Per-agent fields therefore live
in `host_agent_meta`, not `host_agents`. So rolling back is just running the
previous version; `tests/migration_test.py` proves it by replaying both the v0
and schema-2 hub's SQL against an upgraded database.

The host agents have to roll back with the hub, though. Since #15 the host
agent sends `v: 1`, and a v0 hub refuses any version but 0. So after the hub
goes back to v0, a v1 host agent that starts up exits 1 when `host_register`
is refused, and one that is already running gets a failed heartbeat every
interval and its host shows as down. Run the v0 host agent build (from before
#15) on each machine until the hub is upgraded again. The other direction
needs nothing: the v1 hub still accepts v0 host agents.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `RELAY_HEARTBEAT_SECONDS` | 30 | How often the hub asks hosts to send a heartbeat |
| `RELAY_HOST_STALE_SECONDS` | 90 | Silence after which a host is marked down |
| `RELAY_COMMAND_TTL_SECONDS` | 3600 | Maximum lifetime for an undelivered queued command |
| `RELAY_FETCH_MAX_SECONDS` | 240 | Cap on `host_fetch` long-poll `wait_seconds` (advertised in `host_register`) |
| `RELAY_COMMAND_RESULT_ALERT_SECONDS` | 600 | Silence after delivery before alerting once about a missing `host_result` |
| `RELAY_ESCALATION_TTL_SECONDS` | 3600 | How long an open escalation stays in `relay escalations` (answers outlive this TTL) |
