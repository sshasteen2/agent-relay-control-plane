# Hub ↔ host agent protocol (draft of protocol v1)

**Status:** approved in #6 as the v1 target; cutover plan in #13;
commands contract in #21. The hub speaks v1 and still accepts v0 (#14).
The host agent speaks v1 (#15).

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

| Step | Direction | Call |
|---|---|---|
| Register | host → hub | `host_register` |
| Heartbeat + status | host → hub | `host_heartbeat` |
| Fetch commands | host → hub | `host_fetch` (long poll, v1 only) |
| Ack command result | host → hub | `host_result` (v1 only) |
| Escalate a blocked agent's card | host → hub | `host_escalate` (v1 only) |
| Status view | any reader → hub | `list_hosts` |

v0 carries escalation state in the heartbeat (`state: "blocked"`, which
the hub alerts on). `host_escalate` (v1) delivers the full card of §6 —
structured options and an escalation id — immediately instead of at the
next heartbeat; the hub dedupes on `(host, escalation_id)`.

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
  "fetch_max_seconds": 240, "versions": [0, 1] }
```

`versions` lists every protocol version the hub speaks, so a host agent
can tell what it may fall back to. During the v0 → v1 cutover that is
`[0, 1]`; it becomes `[1]` once the hub drops v0.

`fetch_max_seconds` is the hub's `host_fetch` long-poll cap
(`RELAY_FETCH_MAX_SECONDS`, default 240), so the host agent can set its
HTTP timeout above it. It ships in the same hub release as `host_fetch`,
so a `host_register` reply without `fetch_max_seconds` means the hub has
no `host_fetch` at all: do not fetch, keep heartbeating, and check again
on the next register. A 404 on `host_fetch` means the same — back off,
keep heartbeating, and never exit.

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

Registration is idempotent while the invite identity is unchanged:
the invite identity maps to a stable `host_id`, so reconnects and full
reboots resume the same identity and the same queued commands — nothing
comes back as a new host. Commands are bound to the host invite's
`token_hash` when queued, and `host_fetch` delivers a command only if
the invite's hash still matches. Escalations record the same hash when
opened, and a card whose host row is gone, whose invite is gone, or whose
hash no longer matches counts as closed: it takes no answer and suppresses
no alerts. Revoking the invite, forgetting the
host, or re-inviting (with or without `--host`) closes queued commands
as `rejected` (with reason), closes open escalations, and resets
`tier_ceiling` to 1; any command already delivered without a result
closes as `failed`. The CLI prints what closed, including that the action
may have run, and sends no alert.

A `name` that doesn't match the invite identity is refused with
`unauthorized` and audited — the hub knows the host by its invite.
`tier_ceiling` (1–3, default 1, view) caps the command tiers the hub
will deliver to this host; tier 4 (`agent.answer`) is gated by the
issuer — only an identity with `commands.issue` issues it — not by the
ceiling, though it
still requires the host to advertise `agent.answer`. The ceiling is set
via `relay host-ceiling` by an identity with `commands.issue` (audited),
never derived from the `actions` the host advertises: actions say what a
host *can* do, the ceiling what the hub *will* deliver, and the hub
checks both at queue time and again at fetch. Lowering the ceiling
closes queued commands above the new ceiling as `rejected`
(`ceiling_lowered`) and prints each closed command (id, action, agent).
No alert: the person who lowered it is at the CLI.

`host_heartbeat` doubles as the heartbeat; a host that stops reporting
goes stale on the hub's side (drop-off alerts), and its queued commands
stay queued until it returns.

**`host_fetch`** (v1 only, long poll):

```json
// request (wait_seconds optional; omitted = fetch_max_seconds, <= 0 = immediate; capped by RELAY_FETCH_MAX_SECONDS, default 240)
{ "v": 1, "wait_seconds": 60 }
// reply (§5 command envelopes in issue order)
{ "v": 1, "commands": [
  { "v": 1, "id": "cmd_01HXYZ...", "action": "agent.wake",
    "args": { "agent": "scribe" }, "tier": 2, "issued_by": "human",
    "ts": "2026-12-14T18:41:00Z", "expires_at": "2026-12-14T19:41:00Z" } ] }
// on timeout
{ "v": 1, "commands": [] }
```

When `wait_seconds` is omitted, the hub long-polls up to
`fetch_max_seconds`; `0` or a negative value returns immediately. On
timeout `host_fetch` returns an empty list and the host agent simply
loops.

**`host_result`** (v1 only):

```json
// request (reason for rejected, detail for failed; both optional)
{ "v": 1, "id": "cmd_01HXYZ...", "outcome": "failed",
  "reason": "", "detail": "herdr: pane gone" }
// reply
{ "v": 1, "ok": true, "id": "cmd_01HXYZ...", "outcome": "failed" }
```

`outcome` must be one of the closed set in §7. For an `agent.answer`
whose dialog is gone, the host reports `outcome: "failed"` with
`detail: "stale_escalation"`. An unknown id or another host's id returns
the exact same `bad_request` (so ids are not an oracle); a command that
has not been delivered or an outcome outside the set is also refused
with `bad_request`.

**`host_escalate`** (v1 only) — sends the §6 card plus `v`:

```json
// request
{ "v": 1, "escalation_id": "esc_01HXYZ...", "agent": "reviewer",
  "kind": "question", "text": "Run the integration test suite (4 min)?",
  "options": [
    { "id": "yes", "label": "Yes, run it", "risk": "normal" },
    { "id": "no",  "label": "No, skip",    "risk": "normal" } ],
  "ts": "2026-12-14T18:42:00Z" }
// reply
{ "v": 1, "ok": true, "escalation_id": "esc_01HXYZ...", "duplicate": false }
```

The hub dedupes on `(host, escalation_id)`; a repeat returns
`duplicate: true` without opening a second card or alert. A host agent
mints a new `escalation_id` for each blocked episode; a repeat of an id
is only ever a retry of the same card, which `duplicate: true` covers
whether or not the hub has closed it. The host's `ts` is
informational; the hub records its own receive time (per §4).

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
  process is gone while the host is still up. While an open escalation
  exists for a `(host, agent)` pair, the hub suppresses the heartbeat's
  "newly blocked" alert; normal alerts resume when the escalation closes
  (see §6).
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

## 5. Commands

The hub queues commands per host; the host agent fetches, executes and
acks. Issuing and answering require the `commands.issue` capability,
seeded on the owner class beside `matrix.manage`. Today only the relay
CLI holds an owner-class credential (so in phase 1 there is no agent
issuing at any tier, and no REST or MCP issuing tools), and it passes
that actor explicitly — there is no default. Envelope:

```json
{
  "v": 1,
  "id": "cmd_01HXYZ...",
  "action": "agent.wake",
  "args": { "agent": "scribe" },
  "tier": 2,
  "issued_by": "human",
  "ts": "2026-12-14T18:41:00Z",
  "expires_at": "2026-12-14T19:41:00Z"
}
```

**Authority tiers:**

| Tier | Actions | Notes |
|---|---|---|
| 1 — view | `status.get` | safe everywhere; host sends an immediate heartbeat first, then `host_result: applied` (results stay payload-free); targets no agent so exempt from per-agent ordering |
| 2 — interact | `agent.wake`, `agent.prompt`, `agent.interrupt` | prompt is state-gated; outcome can be "unknown"; interrupt ends the current turn only |
| 3 — lifecycle | `agent.start`, `agent.stop` | changes what runs on a machine; `stop` ends the process |
| 4 — human only | `agent.answer` | see §6; never executed autonomously; not limited by `tier_ceiling` |

**Action arguments** — anything not listed here is rejected:

| Action | `args` |
|---|---|
| `status.get` | `{}` |
| `agent.wake` | `{agent}` |
| `agent.prompt` | `{agent, text, timeout_s?}` |
| `agent.interrupt` | `{agent}` |
| `agent.start` | `{agent, harness, mode: resident\|oneshot, cwd?, args?}` |
| `agent.stop` | `{agent}` |
| `agent.answer` | `{escalation_id, option \| text}` |

Unknown actions get a structured rejection, never a guess. The host
agent reports its supported actions at `register` so the hub can decline
early (`unsupported_action` at queue time, or `unsupported` at fetch if
the host re-registered without the action).

The host runs commands for the same agent serially in fetch order; it
may issue a new `host_fetch` while earlier commands are still executing
only if that per-agent order holds — draining the batch first is the
simple way. Different agents on one host may run in parallel, and
`status.get` targets no agent so it is exempt from per-agent ordering.
A host may have at most 100 queued commands; queuing past the cap is
refused with `rate_limited` and a clear message. `agent.prompt` carries
text only, capped at 8 KB (8,192 bytes of UTF-8, a payload limit: Python
`len(text.encode())`, Go `len(text)`) — large payloads belong in files
the agent can read, referenced by path, not inlined into the command.
`timeout_s`, when given, must be a whole number of seconds from 1 to 3600
inclusive. The hub refuses a fraction or anything outside that range with
`bad_request` and does not clamp it, so a host can decode the value as an
int; the host clamps a value the hub accepted down to the host's own
maximum, which may be lower. `agent` and `harness` are at most 80
characters (a display limit: Python `len()`, Go `utf8.RuneCountInString`),
the same way a heartbeat stores a name, so a name the hub kept can be
named in a command. `agent.start`'s `args` is at most 50 strings, each at
most 1,024 bytes of UTF-8. Over any of these the hub refuses the command
with `bad_request` and does not truncate: a shortened name would point
at a different agent.

## 6. Escalation and answers

When an actuator reports `blocked`, the host agent escalates via
`host_escalate`:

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
  Any unknown `risk` value is treated as `"standing-permission"`, so a
  mistake fails safe. An omitted `risk` on a `question` card is treated
  the same way. A generic `blocked` card's options are a fixed set, and
  an omitted `risk` there stays `"normal"`.
- **Card limits.** Anything over a limit is refused with `bad_request`,
  never cut. Lengths are counted in Unicode characters (display limits:
  Python `len()`, Go `utf8.RuneCountInString`):
  - `text`: at most 2,000 characters
  - `options`: 1 to 8 entries
  - option `id`: at most 64 characters, `[a-z0-9_-]`, unique within
    the card
  - option `label`: at most 80 characters
  - `escalation_id`: at most 128 characters
  - free-text answer (`relay answer --text`): at most 2,000 characters
- While an open escalation exists for a `(host, agent)` pair, the hub
  suppresses the heartbeat's "newly blocked" alert; normal alerts resume
  once the escalation closes. The hub closes an open escalation when its
  answer is applied, when `ignore` is chosen, when a heartbeat reports
  that agent in any state other than `blocked`, when a heartbeat no
  longer lists the agent, or when the host is revoked, forgotten, or
  re-invited. An answer to an escalation the hub has closed — by any
  close event, or because the host row is gone, the invite is gone, or the
  invite hash no longer matches — is refused with `stale_escalation`,
  carrying the reason. If an answer is already in flight when a heartbeat
  unblocks the agent, the host still re-checks state at delivery and
  reports `outcome: "failed"` with `detail: "stale_escalation"`.
- The `answer` command (`agent.answer` with `escalation_id` plus either
  `option` or free text, not both) is tier 4: issued by an identity with
  `commands.issue`, delivered through the state-gated actuator, audited
  with the responder's identity. The hub refuses a payload that carries
  both. One answer may be in flight per escalation; another is allowed
  only after the first fails or expires.
- Escalations leave the hub's alert surface after a TTL, but answers
  outlive that TTL: the hub never refuses an answer because the card is
  old. Only the host decides staleness — the actuator re-checks state at
  delivery and reports `outcome: "failed"` with
  `detail: "stale_escalation"` once the agent is no longer blocked. The
  host agent never declines on a timer, and it never closes a question itself.

### Generic blocked cards

For drivers that detect a blocked agent without dialog text or
structured options (such as herdr's socket API), the host may send a
generic card with `"kind": "blocked"` and options from `wake`,
`prompt`, `interrupt`, and `ignore`:

- The card offers only the actions the host advertises and its
  `tier_ceiling` allows (plus `ignore`). At the default `tier_ceiling`
  of 1 only `ignore` is offered, so the card notes that options were
  withheld by the ceiling and how to raise it (`relay host-ceiling`).
- Rather than queuing `agent.answer` (tier 4, which bypasses
  `tier_ceiling`), the hub maps the chosen option to the corresponding
  real command (`agent.wake`, `agent.prompt` with `--text`, or
  `agent.interrupt`), running the usual `tier_ceiling` and advertised-
  `actions` checks.
- Choosing `ignore` closes the card without queuing a command.
- `agent.answer` stays reserved for real dialog cards
  (`"kind": "question"`).

## 7. Outcomes, idempotency, retries

- **Delivery is at most once.** `host_fetch` claims commands as
  `delivered` inside the same transaction that hands them out, and the
  hub never redelivers them — including when a fetch reply is lost in
  transit after the hub commits the claim, which leaves the command
  `delivered` without a result. If no `host_result` arrives within
  `RELAY_COMMAND_RESULT_ALERT_SECONDS` (default 600), the hub's overdue
  sweep marks each such command once and sends one summary alert for the
  commands that sweep newly marks, in the same transaction; the command
  stays `delivered` so a late `host_result` is still accepted. Command ids
  are unique (the host agent may dedupe in memory within a run, without
  needing persistent dedupe across restarts).
- `outcome` is a closed set: `applied`, `rejected` (with `reason`),
  `expired`, `unsupported`, `failed` (with `detail`), or — for
  `agent.prompt` — `submitted-unknown`: the actuator submitted but the
  turn's fate is unproven (including when `agent.prompt` hits its
  `timeout_s`). `submitted-unknown` is never retried automatically; a
  human decides whether to resend.
- **Hub-recorded outcomes.** When a command cannot be delivered, the hub
  closes it directly and audits every closure. Alerts are for what the
  hub does with nobody present, one summary for each of those moments:
  the watchdog's expiry sweep sends one summary, its overdue-result sweep
  sends one summary, and each batch a fetch checks sends one summary for
  the commands that batch closes (expired, unsupported, over the ceiling,
  or `invite_replaced`), in the same transaction as those closures, rather
  than one alert per command.
  Lowering a ceiling, replacing or revoking an invite,
  forgetting a host, and cancelling print what they closed and send no
  alert; a delivered command closed that way says the action may have run:
  - `expired`: `expires_at` or TTL passed (at fetch or by the watchdog).
  - `rejected` (with reason): `tier_ceiling` lowered (`ceiling_lowered`),
    invite revoked or replaced (re-invited), host forgotten, or command
    cancelled.
  - `unsupported`: the host no longer advertises the action at fetch.
  - `failed`: a command already `delivered` without a result when the
    host's invite is revoked (the action may have run).
  A command whose host row is gone, whose invite is gone, or whose invite
  hash no longer matches is closed by the same watchdog without an alert:
  still queued as `rejected` (`host_forgotten`, `invite_revoked`, or
  `invite_replaced`), already delivered as `failed`.
- **Expiry.** Undelivered commands live for `RELAY_COMMAND_TTL_SECONDS`
  (default 3600). The issuer may pass a shorter `--expires`, never a
  longer one, so `expires_at = min(requested, issued + TTL)`. Expired
  commands are never delivered late: enforced at fetch and by the hub's
  watchdog. The watchdog sends one summary alert for the sweep. A fetch
  that finds commands already expired closes them and includes them in
  that batch's summary, written before the long poll waits or returns.
  The hub's fetch-time check is
  authoritative; the host does not enforce `expires_at` itself (host
  clocks skew and lie, §4).
- **Idempotent acks.** `host_result` is idempotent: re-sending a result
  for the same command id changes nothing and echoes the stored outcome.
  `reason` is kept to 200 characters and `detail` to 2,000 (Unicode
  characters, Python `len()`); longer text is cut.

## 8. Versioning and errors

- `v` is a major version. Within v1, changes are additive: senders may
  add new optional fields and new actions, and receivers must ignore
  fields they don't recognize. A breaking change bumps `v` and both
  sides keep speaking the old version until upgraded. `host_fetch`,
  `host_result`, `host_escalate`, and `fetch_max_seconds` are additive
  within v1, so `versions` stays `[0, 1]`.
- Errors on the `host_*` calls (and auth failures on them) are
  structured: `{"error": {"code": "...", "message": "..."}}`. Existing
  agent tool error shapes are unchanged in v1 — widening structured
  errors to them is a separate later change. Codes are few and stable:
  `unauthorized`, `unknown_host`, `unsupported_action`, `bad_request`,
  `unsupported_version`, `stale_escalation`, `rate_limited`. The hub
  may throttle any identity; limits themselves are hub policy, but the
  code is reserved now. (On `host_result`, a stale escalation is
  reported as `outcome: "failed"` with `detail: "stale_escalation"`.)
- A request whose `v` the hub doesn't speak is refused with
  `unsupported_version`, and the error also carries the hub's
  `versions`, so a newer host agent learns what to fall back to
  without a second call:
  `{"error": {"code": "unsupported_version", "message": "...", "versions": [0, 1]}}`.
  A v0 call (`"v": 0` or no `v`) to `host_fetch`, `host_result`, or
  `host_escalate` is refused with `unsupported_version` in v0's flat
  error shape (`{"error": "..."}`), matching existing v0 error handling.
- `unauthorized` is sent with HTTP 401 for a missing, unknown or
  revoked invite, and 403 for an invite that is valid but not allowed
  this call (an agent invite on a host call, or a `name` that isn't
  the invite's). A host agent treats both as final.

## 9. Audit

The hub logs commands, results, escalations, answers, and
`tier_ceiling` changes in its append-only `audit_log`: command or
escalation id, actor (`issued_by` or responder + `actor_class`), action,
target agent/host, `tier`, outcome, and timestamps (issued / delivered /
completed).
