# Hub v0: what the hub side does today

Tracking issue: [#4](https://github.com/sshasteen2/agent-relay-control-plane/issues/4).
Code: [`agent_relay/hosts.py`](../agent_relay/hosts.py), kept separate from the
relay core.

> **These are the v0 message formats**, the ones the hub and the Go host agent
> ([#7](https://github.com/sshasteen2/agent-relay-control-plane/pull/7)) speak
> today. The protocol spec, [`host-agent-protocol.md`](host-agent-protocol.md)
> ([#6](https://github.com/sshasteen2/agent-relay-control-plane/pull/6)), defines
> v1, and this page and the code move to v1 next.

v0 is **visibility only**: the hub records what host agents report and alerts the
human. It sends no commands.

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

Over REST (`POST /a/<secret>/api/<call>`, JSON body) or MCP (`/a/<secret>/mcp`).
Every call and reply carries `v`, the protocol version (currently `0`); the hub
refuses versions it doesn't speak. Host calls ignore fields they don't
recognize, so later versions can add optional fields; agent calls stay strict.

**`host_register`**: once at startup, and again after a restart.

```json
{"v": 0, "platform": "windows", "agent_version": "0.0.1"}
```
Reply:
```json
{"v": 0, "registered": "laptop", "heartbeat_every_seconds": 30, "stale_after_seconds": 90}
```

**`host_heartbeat`**: every `heartbeat_every_seconds`, with the full list of
agents on the machine. The list replaces the previous one. Each agent may
appear only once; a heartbeat that lists one twice is refused, and the last good
report stays in place.

```json
{"v": 0, "agents": [
  {"agent": "claude-code", "harness": "claude-code", "state": "working"},
  {"agent": "hermes", "harness": "hermes", "state": "blocked", "detail": "approval needed"}
]}
```
Reply: `{"v": 0, "ok": true, "next_heartbeat_in_seconds": 30}`

Agent states: `working`, `standby`, `blocked`, `idle`, `done`, `dropped`, `unknown`.

**`list_hosts`**: anyone connected can read the status view.

## What the hub does with it

- **Status view:** `relay hosts` lists every machine (UP or DOWN, when it was last
  heard from) and the agents on it.
- **Drop-off alerts:** a background watchdog checks every 15 seconds. A host that
  misses heartbeats for `RELAY_HOST_STALE_SECONDS` (default 90) is marked DOWN,
  and the human is alerted once. They're told again when it comes back.
- **Agent alerts:** the human is alerted when a host reports an agent newly
  `dropped` or newly `blocked`. No repeats while the state stays the same.
- **Where alerts go:** the relay's console, and the `alerts` thread
  (`relay tail --thread alerts`).
- **Audit log:** registrations, host invites, hosts marked down, and forgotten
  hosts, each with an actor, target and tier. `relay audit` shows it. Every
  control verb will be logged here too.
- **Refused host calls are audited** with `result: refused` and the reason:
  an agent invite posing as a host, a host reporting under another name, an
  unsupported version, or an unknown or missing invite on a `host_*` call
  (actor `unverified`). Refusals of other paths aren't logged, so internet
  noise doesn't flood the log.
- **A wrong secret is always a 401**, whether it's in the URL or a Bearer
  header, on local and public relays alike. A host agent can treat 401 as "my
  invite was revoked" and exit, instead of retrying forever.
- **Forgetting a host cuts it off:** `relay forget-host <host>` removes it from
  the status view and revokes its host invite, so it can't re-register with its
  old secret. To bring the machine back, create a new invite with
  `relay invite <host> --host`. The audit log keeps its history.
- **Revoking isn't forgetting:** `relay revoke <host>` only cancels the invite.
  The machine stays in the status view and will show as DOWN, with a drop-off
  alert. Use `forget-host` to remove a machine for good.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `RELAY_HEARTBEAT_SECONDS` | 30 | How often the hub asks hosts to send a heartbeat |
| `RELAY_HOST_STALE_SECONDS` | 90 | Silence after which a host is marked down |

## Questions for the spec

The five open questions from this draft were answered on
[#5](https://github.com/sshasteen2/agent-relay-control-plane/pull/5), and the
answers are now part of the spec, [`host-agent-protocol.md`](host-agent-protocol.md).
