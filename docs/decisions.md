# Decisions

Agreed decisions for the control plane, newest section last. Each one links to
where it was discussed. To change a decision, open an issue or PR and update
this file when it's settled.

## 2026-12-14: Direction and first steps ([#1](https://github.com/sshasteen2/agent-relay-control-plane/issues/1))

**Goal.** One command center to see, coordinate and manage every agent, whether
it runs in a terminal on one of our machines or in its own app or cloud.

**The relay core stays lightweight.** It keeps working on its own; the control
plane is an optional layer on top.

**A host agent runs on each machine.** A small per-machine program that connects
to the hub with its own invite identity, reports heartbeats and agent status,
and later carries out commands sent through the hub.
- Written in Go, cross-built in CI for Windows and Linux as a single file.
- Runs as the user, not as a system service (`systemd --user` on Linux, a
  logon task on Windows), because harnesses need the user's environment and
  credentials.

**herdr is one driver, not a requirement.** The hub and protocol stay
harness-agnostic. On hosts with herdr, the host agent uses herdr's local socket
API (sessions, agent state, prompts). On hosts without it, the host agent
drives harnesses directly in headless mode.

**Never auto-answer.** Prompts go only through actuator APIs with state gating,
and approval dialogs always escalate to a human. The host agent never answers
them itself. This is a protocol principle, not a convention.

**One hub for now, federation later.** The command envelope is versioned from
day one, so several hubs sharing state can come later without breaking anything.

**Visibility first, then control in tiers.**
1. Host agent v0: register, heartbeat, status. No control.
2. Alerts: drop-off detection (heartbeat vs. the hub's last-seen time).
   Timeout-approaching alerts depend on the harness and land with the drivers.
3. Control verbs: wake first, then start/stop, each behind an action tier
   (view < prompt/wake < spawn/stop) and audit-logged per action.

**Later tier: an answer action.** When an agent is blocked on a question or
approval, the host agent escalates it to the human with structured options,
and the human's answer routes back through the hub.

**Spec before code.** The hub ↔ host agent protocol is written down first as a
language-agnostic spec (`docs/host-agent-protocol.md`), so each side can change
without breaking the other.

**Who's doing what**
- Spec draft: @devinslick ([#2](https://github.com/sshasteen2/agent-relay-control-plane/issues/2))
- Host agent v0 (Go): @devinslick ([#3](https://github.com/sshasteen2/agent-relay-control-plane/issues/3))
- Hub v0 (Python): @sshasteen2 ([#4](https://github.com/sshasteen2/agent-relay-control-plane/issues/4))

## 2026-12-16: The messaging matrix ([#8](https://github.com/sshasteen2/agent-relay-control-plane/issues/8))

**Who may message whom is gated by capability.** Changing the matrix (`allow`,
`deny`, `set_strict`) requires the `matrix.manage` capability, seeded on the
`owner` class. Today only the CLI holds an owner-class credential (it's local to
`relay.db`, so physical access means operator) and there is no agent tool for
it, so phase 1 stays CLI-only in practice while the rule lives in the core for
any future surface. One check in `core.send_message` covers every transport, A2A
included later.

**Strict mode is a setting, on with `--public`.** It's stored in the database
(unset, on or off). `serve --public` turns it on when it's unset and never
overrides the human's choice. Local relays stay as they were.

**The human is always reachable, both ways.** Grants are two-way by default
(`--one-way` when meant). Broadcasts need their own grant. A message to several
agents is refused as a whole if any one of them isn't allowed.

**Existing pairs are carried over once (observed directions only).** The first
time strict mode turns on, each observed direct direction between registered
agents stays allowed one-way, marked and audited as `carried_over`, and printed
for review with a hint for any unobserved reverse direction. Broadcasts and the
human don't count. It never happens again, so turning strict mode off for a
while can't widen it.

**Only verified identities send in strict mode, and today only the CLI holds an
owner-class credential.** A name from an invite is verified; a self-declared one
isn't. The CLI speaks as `human` because it's local to `relay.db` (physical
access means operator). The server sets `verified` from the invite, and REST
can't override it. MCP and REST refuse `human` and `all` as caller names in
every mode.

**Identity classes and capabilities are data.** No new code treats "the human" as
a singleton: it's the first `owner`-class identity. Reachability is the pair
matrix; capabilities are separate, and phase 1 enforces `broadcast`,
`matrix.manage`, and `commands.issue` (issuing host commands).

**The core keeps its own audit** of grants, revocations, strict-mode changes,
carry-overs and refusals, not every allowed message.

**Out of scope for phase 1:** reading stays open (a `read` capability later),
per-thread grants (the column is reserved), viewer-class humans, and A2A
identities. Details: [docs/matrix.md](matrix.md).

## 2026-12-18: Commands — delivery, ceiling, authorization ([#21](https://github.com/sshasteen2/agent-relay-control-plane/issues/21))

Delivery and the separate ceiling command were agreed with @devinslick on
[#21](https://github.com/sshasteen2/agent-relay-control-plane/issues/21).
`commands.issue`, and which closures alert, came from the
[#24 review](https://github.com/sshasteen2/agent-relay-control-plane/pull/24#issuecomment-8231716093).
The contract is [docs/host-agent-protocol.md](host-agent-protocol.md). The hub
side is in.

The Go host agent advertises only `status.get` (`host-agent/protocol.go`). It
does not call `host_fetch` or `host_escalate`, so it does not send escalations.
The hub refuses any other action for that host at queue time with
`unsupported_action`.

**Delivery is at most once.** `host_fetch` marks a command `delivered` in the
same transaction that hands it out, and the hub never redelivers it. Commands
come out in issue order. If no `host_result` arrives within
`RELAY_COMMAND_RESULT_ALERT_SECONDS` (default 600), the human gets one summary
alert and the command stays `delivered`, so a late result is still accepted.

**The ceiling is its own command, not part of the invite.** `relay host-ceiling
<host> <1-3>` sets it (default 1, view). It is never derived from the `actions`
a host advertises. Revoking the invite, replacing it, or forgetting the host
resets it to 1. The hub checks it when a command is queued and again when it is
fetched. Tier 4 (`agent.answer`) is not limited by it, and still needs
`agent.answer` advertised. Lowering the ceiling closes queued commands above
the new ceiling, except tier 4, as `rejected` (`ceiling_lowered`), and the CLI
prints each one. Ceiling changes, cancel, revoke, forget and re-invite print
what they closed and send no alert
([#24 review](https://github.com/sshasteen2/agent-relay-control-plane/pull/24#issuecomment-8231716093)).
Expiry, a missing `host_result`, and the commands a fetch closes each get one
summary alert, because nobody is at the CLI for those.

**Issuing requires `commands.issue`.** The capability is seeded on the owner
class, beside `matrix.manage`, and the caller passes the actor with no default
([#24 review](https://github.com/sshasteen2/agent-relay-control-plane/pull/24#issuecomment-8231716093)).
Today only the local relay CLI holds an owner-class credential, and there is
no REST or MCP tool for issuing or answering. Agents don't issue at any tier.
