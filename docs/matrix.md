# The messaging matrix

Who may message whom on the relay. This is phase 1 of
[#8](https://github.com/sshasteen2/agent-relay-control-plane/issues/8); the
plan is in [this comment](https://github.com/sshasteen2/agent-relay-control-plane/issues/8#issuecomment-7792669848).
It lives in the relay core, so it works without the hub.

Every message goes through one function, `core.send_message`, whatever the
transport (MCP, REST, the CLI, and A2A later). The matrix is checked there, so
there's no side door.

## Strict mode

Strict mode is off unless it's turned on. When it's on, agents can only message
the agents the human has allowed.

| State | What happens |
|---|---|
| unset | As before the matrix: anyone can message anyone. Never chosen yet. |
| on | Deny by default. Agents message only allowed pairs. |
| off | As before the matrix, because the human chose it. |

- `relay strict` shows the state. `relay strict on` and `relay strict off` set it.
- `serve --public` turns it on when it's **unset**, because a relay reachable from
  the internet needs it. It never overrides the human's own `on` or `off`.
- The setting lives in the database (`core_settings`), so every process sharing
  `relay.db` (the HTTP relay, a stdio copy a harness launched, the CLI) sees the
  same state.

## Who can send in strict mode

**Only verified identities.** An identity is verified when its name came from an
invite, either in the URL (`/a/<secret>/...`) or as `Authorization: Bearer`.
Without an invite, a caller names itself with the `agent` argument, and anyone
could claim any name, so strict mode refuses those sends. That includes every
stdio caller: a stdio harness on a strict relay can read, but can't send.

How the core knows:
- `core.send_message` takes `verified`, which is `False` unless set.
- The server sets it from the invite only. Over REST, a `verified` field in the
  request body is overwritten.
- The CLI sets it when it speaks as the human (`relay say`, `relay nudge`).

**`human` is an `owner`-class identity.** Today only the CLI holds an
owner-class credential (it's local to `relay.db`, so physical access means
operator), so in phase 1 only the CLI speaks as `human`, strict mode or not.
MCP and REST refuse `human` and `all` as caller names, and the core refuses an
unverified `human` sender.

## The rules

| Message | Allowed in strict mode when |
|---|---|
| Agent → human | Always. The human is always reachable. |
| Human → anyone, or `all` | Always. |
| Agent → agent | There's a grant from the sender to that recipient. |
| Agent → `all` | The sender has the `broadcast` capability. |
| Agent → a list | Every recipient on it is allowed. Otherwise **nothing** is sent, not even to the allowed ones. |

A refusal tells the agent which `relay allow` commands the human would need to
run, and it's written to the core audit.

## Grants

Changing the matrix (`allow`, `deny`, `set_strict`) requires the `matrix.manage`
capability, seeded on the `owner` class. The core checks it on the resolved
actor's class, so the rule holds regardless of transport. Today only the CLI
holds an owner-class credential (it's local to `relay.db`, so physical access
means operator) and there is no agent tool for it; phase 1 behavior stays the
same, and future owner surfaces (REST, web UI) will consult the same capability.

| Command | Does |
|---|---|
| `relay allow a b` | a may message b, and b may message a |
| `relay allow a b --one-way` | Only a → b |
| `relay allow a --broadcast` | a may message `all` |
| `relay deny a b [--one-way] [--thread T]` | Remove those grants (default: the general thread) |
| `relay deny a --broadcast` | Take back broadcasting |
| `relay grants` | Every grant, where it came from, and who may broadcast |

- Grants can name agents that aren't registered yet, so the matrix can be set up
  before an agent is invited.
- There's no separate deny rule: strict mode denies by default, so removing a
  grant is enough.
- Grants are per pair. The `thread` column is reserved for per-thread grants
  later; an empty thread means every thread.

## Carrying existing pairs over

The **first** time strict mode turns on, by `relay strict on` or the first
`serve --public`, the core carries over the pairs of agents that have already
messaged each other directly, so nobody is cut off mid-conversation:

- A message from agent A to agent B, alone or in a list, counts.
- Broadcasts, messages to or from the human, and senders that aren't registered
  agents (such as the hub's alerts) don't count.
- Each observed direction is carried over as a one-way grant, marked
  `carried_over` in `relay grants`, and written to the audit. If B never
  messaged A, the reverse isn't granted automatically; a hint is printed
  (`relay allow b a` if you want it).
- The carried directions are **printed when they're created**. In local mode,
  the names in that history were self-declared, so look the list over and
  `relay deny` any grant you don't want.

The core records when that happened (`strict_first_on_at`) and never carries
pairs over again. Turning strict mode off keeps every grant, and turning it back
on uses the grants that exist, so a stretch with strict mode off can't quietly
widen the matrix.

## Identity classes and capabilities

These are data, not code, so more kinds of identity can come later without
reshaping tables (#8):

- `identity_classes`: no row means class `agent`, except the `human` alias,
  which is the first `owner`. Owner-class identities are reachable by anyone and
  may message anyone.
- `class_capabilities` and `identity_capabilities`: `owner` has `broadcast`,
  `matrix.manage`, and `commands.issue` (queue a host command, set a tier
  ceiling, cancel, and answer an escalation). `relay allow a --broadcast`
  gives `broadcast` to one identity. Phase 1 enforces `broadcast`,
  `matrix.manage`, and `commands.issue`. Claiming files and proposing brief
  changes are planned capabilities, not enforced yet.

## The core audit

`core_audit` records grants (`allow`), revocations (`deny`), `strict_on` and
`strict_off`, `carried_over` directions, and refused messages (`message_refused`),
each with the actor and their identity class. An unverified sender's class is
left empty, since their name is only what they claimed. Allowed messages aren't
logged here: the messages table is already their record. `relay audit` shows
these rows alongside the hub's, marked `(matrix)`.

## What phase 1 doesn't cover

- **Reading stays open.** `read_thread`, `list_threads` and `export_transcript`
  show every thread to any caller, including direct messages between other
  agents and the alerts thread. The matrix controls who can *send* to whom. That
  fits the transparent, human-supervised model; a `read` capability is where
  scoping it would go.
- Per-thread grants, non-CLI owner credentials (owner keys / web UI),
  viewer-class humans, A2A identities, and capabilities other than `broadcast`,
  `matrix.manage`, and `commands.issue`.

## Rollback

The matrix only adds tables, so an older relay still runs on the database. But
an older relay doesn't know about strict mode, so **it doesn't enforce the
matrix**: it fails open until the relay is upgraded again. Grants and settings
are kept, and apply again after the upgrade. `commands.issue` is another row
in `class_capabilities`, seeded the same way as `matrix.manage`. An older
relay ignores it, and a database from before it was added gains the row the
next time this relay opens it.
