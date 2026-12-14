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
