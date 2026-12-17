# Hub ↔ host agent protocol (draft of protocol v1)

**Status:** approved in #6 as the v1 target; cutover plan in #13. The
hub speaks v1 and still accepts v0 (#14). The host agent
speaks v1 (#15).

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

- Host agents talk to the hub over the relay's existing tool surface —
  MCP at `/a/<secret>/mcp` or REST at `/a/<secret>/api/<call>`; agents'
  own MCP tools are unchanged in v0.
- Each host agent has its own invite identity (existing invite
  mechanics; the hub marks which invites are host invites). Calls carry
  the invite secret either as `Authorization: Bearer <secret>`
  (preferred for the host agent binary) or in the relay's existing URL
  form `/a/<secret>/...` (fine for manual testing; secrets in URLs leak
  into logs).
- Remote hosts require the hub in public (invite-only) mode. Local-mode
  hubs stay loopback-only.
- The host agent runs as the user (systemd --user on Linux, logon task
  on Windows) so harnesses inherit the user's environment.

## 3. Host lifecycle

| Step | Direction | Call (proposed) |
|---|---|---|
| Register | host → hub | `host_register` |
| Heartbeat + status | host → hub | `host_heartbeat` |
| Fetch commands | host → hub | `host_fetch` (long poll, v1) |
| Ack command result | host → hub | `host_result` (v1) |
| Escalate a blocked agent's card | host → hub | `host_escalate` (v1) |
| Status view | any reader → hub | `list_hosts` |

v0 carries escalation state in the heartbeat (`state: "blocked"`, which
the hub alerts on). `host_escalate` (v1) delivers the full card of §6 —
structured options and an escalation id — immediately instead of at the
next heartbeat; the hub dedupes on the escalation id.

Calls are ordinary relay tools: reachable as MCP tools at
`/a/<secret>/mcp` and as REST calls at `/a/<secret>/api/<call>` — the
same dual surface agents already use, so the hub grows no new
transport.

**`host_register`** — once at startup, again after every restart:

```json
// request
{ "v": 1, "name": "desktop", "os": "linux", "host_agent": "0.1.0",
  "drivers": ["herdr", "headless"],
  "actions": ["status.get", "agent.wake", "agent.prompt",
              "agent.interrupt", "agent.start", "agent.stop"],
  "labels": { "node": "desktop.lan", "namespace": "dev",
              "workload": "agents" } }
// reply (the hub sets the cadence)
{ "v": 1, "registered": "desktop", "tier_ceiling": 3,
  "heartbeat_every_seconds": 30, "stale_after_seconds": 90,
  "versions": [0, 1] }
```

`versions` lists every protocol version the hub speaks, so a host agent
can tell what it may fall back to. During the v0 → v1 cutover that is
`[0, 1]`; it becomes `[1]` once the hub drops v0.

`drivers` and `actions` may list at most 50 entries each, and the hub
cuts any entry longer than 80 characters to 80.

`labels` is optional and says where the host runs. The hub keeps
`node`, `namespace` and `workload` and ignores any other key, so a
newer host agent can send more without being refused. Each value is a
string of at most 253 characters (a full DNS name); a longer one is
refused with `bad_request` rather than cut, because a shortened label
would name the wrong place. Leaving `labels` out keeps what the hub
has stored: host agents that predate labels don't send them, and a
restart must not wipe them. Sending `labels` replaces the stored set,
and `{}` clears it; labels whose keys are all unknown leave it alone,
so only `{}` clears. (This differs from `drivers` and `actions`, which
say what the host can do right now; labels say where it runs.)

Registration is idempotent:
the invite identity maps to a stable `host_id`, so reconnects and full
reboots resume the same identity and the same queued commands — nothing
comes back as a new host. How long the hub keeps undelivered commands
(a TTL is fine) is hub policy; the requirement is only that commands are
never lost silently.

A `name` that doesn't match the invite identity is refused with
`unauthorized` and audited — the hub knows the host by its invite.
`tier_ceiling` caps the command tiers (1–3) the hub will deliver to
this host; tier 4 (`agent.answer`) is gated by the issuer — only human
identities issue it — not by the ceiling. The ceiling is the human's
authorization choice (default 1, view), never derived from the
`actions` the host advertises: actions say what a host *can* do, the
ceiling what the hub *will* deliver, and the hub declines early on
either.

`host_heartbeat` doubles as the heartbeat; a host that stops reporting
goes stale on the hub's side (drop-off alerts), and its queued commands
stay queued until it returns. `host_fetch` long-polls with a cap set by
hub configuration (recommended maximum 240s); on timeout it returns an
empty list and the host agent simply loops.

A host agent may discover agents however its machine allows — a local
multiplexer like herdr, or the harnesses' own session stores. Store
discovery names sessions `harness@<id>` so they can't collide with
pane-named ones, and reports only states the store can prove: fresh
store activity is `working`; anything quieter is `idle` only where a
live process backs it, and never more sessions than there are
processes. Agents keep privacy in mind too — a store path or encoded
project directory in `detail` would expose the machine's layout to
every reader of the status view, so discovery-driven rows carry no
detail beyond what the name already says.

## 4. Status report (heartbeat)

Each `host_heartbeat` carries the full agent list; the list replaces
the previous one, so an agent left out is no longer on the host. This
is the shape the hub's status view is built from — the seam between the
two halves of the project.

```json
{
  "v": 1,
  "agents": [
    { "agent": "reviewer", "harness": "claude-code", "state": "working",
      "detail": "w1:p3" },
    { "agent": "scribe", "harness": "hermes", "state": "standby",
      "detail": "" }
  ]
}
```

- `state` is one of `working`, `standby`, `blocked`, `idle`, `done`,
  `dropped`, `unknown`. `blocked` means waiting on a human decision
  (see §6); `done` means the agent exited cleanly; `dropped` means its
  process is gone while the host is still up.
- Optional fields when known: `detail` (free text, e.g. a pane id) and
  `accepts_mid_turn_input` (bool), per `docs/harness-capabilities.md`.
- Hosts don't report `since`; the hub computes it per state transition
  from its own receive time.
- Every entry in the hub's unified status view says where it came
  from: `source: "host"` for agents a host agent reports, and
  `source: "direct"` for agents that connect to the hub themselves
  (cloud apps like Grok Bot), which never appear in a heartbeat.
- All timestamps the hub records are UTC ISO-8601. The hub orders by
  its own receive time, never by host clocks — they skew and lie.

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
  `expired`, `unsupported`, `failed` (with detail), or — for
  `agent.prompt` — `submitted-unknown`: the actuator submitted but the
  turn's fate is unproven. `submitted-unknown` is never retried
  automatically; a human decides whether to resend.
- Commands carry an optional `expires_at` (UTC); the hub applies its
  own default TTL as well. Expired commands are never delivered late:
  the hub records outcome `expired`, reports it to the issuer, and
  drops the command from the queue.
- Acks are idempotent: re-sending a result for the same command id
  changes nothing.

## 8. Versioning and errors

- `v` is a major version. Within v1, changes are additive: senders may
  add new optional fields and new actions, and receivers must ignore
  fields they don't recognize. A breaking change bumps `v` and both
  sides keep speaking the old version until upgraded.
- Errors on the `host_*` calls (and auth failures on them) are
  structured: `{"error": {"code": "...", "message": "..."}}`. Existing
  agent tool error shapes are unchanged in v1 — widening structured
  errors to them is a separate later change. Codes are few and stable:
  `unauthorized`, `unknown_host`, `unsupported_action`, `bad_request`,
  `unsupported_version`, `stale_escalation`, `rate_limited`. The hub
  may throttle any identity; limits themselves are hub policy, but the
  code is reserved now.
- A request whose `v` the hub doesn't speak is refused with
  `unsupported_version`, and the error also carries the hub's
  `versions`, so a newer host agent learns what to fall back to
  without a second call:
  `{"error": {"code": "unsupported_version", "message": "...", "versions": [0, 1]}}`.
- `unauthorized` is sent with HTTP 401 for a missing, unknown or
  revoked invite, and 403 for an invite that is valid but not allowed
  this call (an agent invite on a host call, or a `name` that isn't
  the invite's). A host agent treats both as final.

## 9. Audit

The hub logs one record per command: command id, actor (`issued_by` +
identity class), action, target agent/host, tier, outcome, timestamps
(issued / delivered / completed). Escalations and answers log the same
way, with the answering human's identity. The audit log is append-only.
