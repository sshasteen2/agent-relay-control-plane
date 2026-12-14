# Hub ↔ host agent protocol (v0 draft)

**Status:** draft for discussion — nothing here is built yet.

This is the contract between the hub and the host agent. It is
language-agnostic on purpose: the hub is Python, the host agent is Go,
and the spec is what lets either side change without breaking the other.

## 1. Principles

- **Visibility before control.** Everything a host agent reports works
  before anything it can be told to do.
- **The hub never initiates.** Host agents poll. The hub stores commands
  until the host agent asks for them, so a disconnected host drains its
  backlog on reconnect (store-and-forward for free).
- **Prompts are state-gated; dialogs always escalate.** A prompt is
  delivered only through an actuator that confirms the agent can accept
  input. An agent waiting on a question or approval dialog is escalated
  to the human as a card with structured options. **Nothing on the host
  side ever auto-answers.** This is the control-plane twin of the relay
  rule that agents treat each other's messages as information, not
  orders.
- **Every action is audited.** The hub records actor, action, target,
  time and outcome for every command, including reads where cheap.

## 2. Transport and identity

- Host agents talk plain REST to the hub (the existing `/api` surface
  grows host endpoints; agents' MCP tools are unchanged in v0).
- Each host agent has its own invite identity (existing invite
  mechanics). Authentication is `Authorization: Bearer <secret>` —
  secrets in URL paths are avoided because they leak into logs.
- Remote hosts require the hub in public (invite-only) mode. Local-mode
  hubs stay loopback-only.
- The host agent runs as the user (systemd --user on Linux, logon task
  on Windows) so harnesses inherit the user's environment.

## 3. Host lifecycle

| Step | Direction | Endpoint (proposed) |
|---|---|---|
| Register | host → hub | `POST /hosts/register` |
| Heartbeat + status | host → hub | `POST /hosts/{host_id}/status` |
| Fetch commands | host → hub | `GET /hosts/{host_id}/commands?wait=N` |
| Ack command result | host → hub | `POST /hosts/{host_id}/commands/{id}/result` |

`register` returns the host's id, its configured authority tier ceiling,
and the envelope versions the hub speaks:

```json
// request
{ "v": 1, "name": "desktop", "os": "linux", "host_agent": "0.1.0",
  "actions": ["status.get", "agent.wake", "agent.prompt",
              "agent.interrupt", "agent.start", "agent.stop"] }
// response
{ "v": 1, "host_id": "host_01HXYZ...", "tier_ceiling": 3, "versions": [1] }
```

Registration is idempotent:
the invite identity maps to a stable `host_id`, so reconnects and full
reboots resume the same identity and the same queued commands — nothing
comes back as a new host. How long the hub keeps undelivered commands
(a TTL is fine) is hub policy; the requirement is only that commands are
never lost silently.

`status` doubles as the heartbeat; a host that stops reporting goes
stale on the hub's side (drop-off alerts), and its queued commands stay
queued until it returns. The long poll is capped by hub configuration
(recommended maximum 240s); on timeout the endpoint returns an empty
list and the host agent simply loops.

## 4. Status report

One report covers the host and every agent it can see. This is the
shape the hub's status view (and `list_agents`) is built from — the
seam between the two halves of the project.

```json
{
  "v": 1,
  "host": {
    "name": "desktop",
    "os": "linux",
    "host_agent": "0.1.0",
    "drivers": ["herdr", "headless"]
  },
  "ts": "2026-12-14T18:40:00Z",
  "agents": [
    {
      "name": "reviewer",
      "harness": "claude-code",
      "driver": "herdr",
      "state": "working",
      "detail": "w1:p3",
      "since": "2026-12-14T18:12:00Z"
    },
    {
      "name": "scribe",
      "harness": "hermes",
      "driver": "headless",
      "state": "standby",
      "detail": "",
      "since": "2026-12-14T17:55:00Z"
    }
  ]
}
```

- `state` is one of `working`, `standby`, `idle`, `blocked`, `unknown`.
  `blocked` means waiting on a human decision (see §6).
- `driver` says who knows this agent: `herdr` (socket API), `headless`
  (spawned by the host agent itself), or `external` (seen but not
  managed).
- Agents that connect to the hub directly (cloud apps like Grok Bot)
  never appear in a status report; the hub marks their entries
  `source: "direct"` and keeps them in the same unified view.
- All timestamps are UTC ISO-8601. The hub orders by its own receive
  time, never by host clocks — they skew and lie.
- Optional per-agent capability fields appear when known:
  `accepts_mid_turn_input` (bool), per `docs/harness-capabilities.md`.

## 5. Commands

The hub queues commands per host; the host agent fetches, executes and
acks. Envelope:

```json
{
  "v": 1,
  "id": "cmd_01HXYZ...",
  "action": "agent.wake",
  "args": { "agent": "scribe" },
  "issued_by": "human",
  "ts": "2026-12-14T18:41:00Z"
}
```

**Authority tiers** (advisory labels in v0; enforced by hub access
control later):

| Tier | Actions | Notes |
|---|---|---|
| 1 — view | `status.get` | safe everywhere |
| 2 — interact | `agent.wake`, `agent.prompt`, `agent.interrupt` | prompt is state-gated; outcome can be "unknown"; interrupt ends the current turn only |
| 3 — lifecycle | `agent.start`, `agent.stop` | changes what runs on a machine; `stop` ends the process |
| 4 — human only | `agent.answer` | see §6; never executed autonomously |

**Action arguments** — anything not listed here is rejected:

| Action | `args` |
|---|---|
| `status.get` | `{}` |
| `agent.wake` | `{agent}` |
| `agent.prompt` | `{agent, text, timeout_s?}` |
| `agent.interrupt` | `{agent}` |
| `agent.start` | `{agent, harness, mode: resident\|oneshot, cwd?, args?}` |
| `agent.stop` | `{agent}` |
| `agent.answer` | `{escalation_id, option?, text?}` |

Unknown actions get a structured rejection, never a guess. The host
agent reports its supported actions at `register` so the hub can decline
early.

Commands targeting the same agent execute in issue order; different
agents on one host may run in parallel. `agent.prompt` carries text
only — large payloads belong in files the agent can read, referenced
by path, not inlined into the command.

## 6. Escalation and answers

When an actuator reports `blocked`, the host agent escalates:

```json
{
  "escalation_id": "esc_01HXYZ...",
  "agent": "reviewer",
  "kind": "question",
  "text": "Run the integration test suite (4 min)?",
  "options": [
    { "id": "yes", "label": "Yes, run it", "risk": "normal" },
    { "id": "no", "label": "No, skip", "risk": "normal" }
  ],
  "ts": "2026-12-14T18:42:00Z"
}
```

- `risk: "standing-permission"` flags any option that grants lasting
  authority ("always allow"). Clients must confirm those separately.
- The `answer` command (`agent.answer` with `escalation_id` + `option`
  or free text) is tier 4: issued by a human client, delivered through
  the state-gated actuator, audited with the responder's identity.
- Escalations leave the hub's alert surface after a TTL, but an
  `agent.answer` for that escalation stays valid while the underlying
  dialog persists: the actuator re-checks state at delivery and fails
  with `stale_escalation` only once the agent is no longer blocked.
  The host agent never declines on a timer — only a human closes a
  question.

## 7. Outcomes, idempotency, retries

- Command ids are unique and the host agent dedupes on them.
- `result` carries one of: `applied`, `rejected` (with reason),
  `unsupported`, `failed` (with detail), or — for `agent.prompt` —
  `submitted-unknown`: the actuator submitted but the turn's fate is
  unproven. `submitted-unknown` is never retried automatically; a human
  decides whether to resend.
- Acks are idempotent: re-sending a result for the same command id
  changes nothing.

## 8. Versioning and errors

- `v` is a major version. Within v1, changes are additive (new optional
  fields, new actions). A breaking change bumps `v` and both sides keep
  speaking the old version until upgraded.
- Every error is structured: `{"error": {"code": "...", "message": "..."}}`.
  Codes are few and stable: `unauthorized`, `unknown_host`,
  `unsupported_action`, `bad_request`, `stale_escalation`,
  `rate_limited`. The hub may throttle any identity; limits themselves
  are hub policy, but the code is reserved now.

## 9. Audit

The hub logs one record per command: command id, actor (`issued_by` +
identity class), action, target agent/host, tier, outcome, timestamps
(issued / delivered / completed). Escalations and answers log the same
way, with the answering human's identity. The audit log is append-only.
