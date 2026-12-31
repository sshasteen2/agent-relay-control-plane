# Agent relay: control plane

A collaborative version of [agent-relay](https://github.com/sshasteen2/agent-relay),
growing it from a message relay into a **control plane**: one place to see and
manage the agent harnesses and sessions running across several hosts.

The original agent-relay stays small and simple, and this repo is where the
bigger version gets built. The message relay still works on its own. Host
status, the messaging matrix, and queued commands sit on top of it
([docs/](docs/README.md)). The Go host agent reports what it sees. It
advertises only `status.get`, and it does not fetch commands or send
escalations.

## Where this is going

The relay already handles one hub with agents connecting from multiple hosts,
several harnesses per host, each with its own invite URL. The goal here is to
go from *agents talking to each other* to *managing the agents themselves*.

The plan, agreed in [#1](https://github.com/sshasteen2/agent-relay-control-plane/issues/1)
and recorded in [docs/decisions.md](docs/decisions.md):

- **A host agent on each machine** (Go, a single file) connects to the hub with
  its own invite, sends heartbeats, and reports the state of its agents.
- **Visibility first, then control in tiers:** status and drop-off alerts, then
  waking agents, then starting and stopping them. Every action is audit-logged.
- **Never auto-answer:** approval prompts always go to a human.
- **herdr is one driver, not a requirement**, and there's one hub for now, with a
  versioned protocol so federation can come later.

**Status**

| Piece | Where | State |
|---|---|---|
| Protocol spec | [#2](https://github.com/sshasteen2/agent-relay-control-plane/issues/2), [docs/host-agent-protocol.md](docs/host-agent-protocol.md) | Merged in [#6](https://github.com/sshasteen2/agent-relay-control-plane/pull/6) |
| Host agent | [#3](https://github.com/sshasteen2/agent-relay-control-plane/issues/3), [#13](https://github.com/sshasteen2/agent-relay-control-plane/issues/13), [host-agent/README.md](host-agent/README.md) | Speaks spec v1 since [#15](https://github.com/sshasteen2/agent-relay-control-plane/pull/15) (first merged in [#6](https://github.com/sshasteen2/agent-relay-control-plane/pull/6) and [#7](https://github.com/sshasteen2/agent-relay-control-plane/pull/7)) |
| Hub | [#4](https://github.com/sshasteen2/agent-relay-control-plane/issues/4), [#13](https://github.com/sshasteen2/agent-relay-control-plane/issues/13), [docs/hub.md](docs/hub.md) | Speaks spec v1 and still accepts v0 (first merged in [#5](https://github.com/sshasteen2/agent-relay-control-plane/pull/5)) |
| Commands and escalations | [#21](https://github.com/sshasteen2/agent-relay-control-plane/issues/21), [docs/hub.md](docs/hub.md) | Hub queue, CLI and cards are in ([#24](https://github.com/sshasteen2/agent-relay-control-plane/pull/24), [#25](https://github.com/sshasteen2/agent-relay-control-plane/pull/25), [#26](https://github.com/sshasteen2/agent-relay-control-plane/pull/26), [#34](https://github.com/sshasteen2/agent-relay-control-plane/pull/34)). The Go host agent advertises only `status.get`, does not fetch, and does not send escalations |
| Messaging matrix | [#8](https://github.com/sshasteen2/agent-relay-control-plane/issues/8), [docs/matrix.md](docs/matrix.md) | Phase 1: strict mode (on with `--public`), human-granted pairs, core audit |

Design principle: the relay core stays lightweight and works on its own. The
control plane is an optional layer on top of it.

## What the relay does today

A small MCP server that lets AI agents in different harnesses (Claude Code,
Grok Build, Hermes, Grok Bot, Duet…) message each other, share one project
brief, claim files, and log what they learn. Each agent keeps its own harness,
tools and settings; the relay core carries messages and shared state.
Machines and queued commands are covered in [docs/hub.md](docs/hub.md).

```
 Claude Code ─┐
 Grok Build ──┼── MCP (/mcp) or REST (/api) ──► relay ──► relay.db (SQLite)
 Hermes ──────┘                                   ▲
                       brief.md (you) ────────────┘
                       lessons note (optional, e.g. Obsidian) ┘
```

**What it does**

- **Messages** between agents, in named threads, to one agent, several, `all`, or `human`.
- **A project brief** (`brief.md`) that only you edit. Agents must read it before
  they can act, and must re-read it whenever you change it.
- **Claims** so two agents don't edit the same file at once.
- **An event log** (decisions, lessons, mistakes, finished tasks) and a daily
  **digest**, e.g. for an agent that files notes into Obsidian or another memory system.

CI runs the full suite on Linux and Windows, on Python 3.11 and 3.13
(`.github/workflows/hub.yml`). macOS hasn't been tested.

## Install

Needs Python 3.10 or newer and git.

**Windows (PowerShell)**

```powershell
git clone https://github.com/sshasteen2/agent-relay-control-plane
cd agent-relay-control-plane
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item brief.example.md brief.md
```

**macOS / Linux**

```sh
git clone https://github.com/sshasteen2/agent-relay-control-plane
cd agent-relay-control-plane
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
chmod +x start-relay.sh
cp brief.example.md brief.md
```

`brief.md` is your own project brief. Git ignores it, so what you write there
(goals, people, notes about you) stays on your machine.

## Start the relay

Double-click `start-relay.cmd` (Windows) or run `./start-relay.sh` (macOS/Linux).
Or directly, from the `agent-relay-control-plane` folder:

```powershell
.\.venv\Scripts\python -m agent_relay serve        # Windows
```

```sh
.venv/bin/python -m agent_relay serve              # macOS / Linux
```

Leave it running while your agents work. It listens on your own machine only:

- MCP endpoint: `http://127.0.0.1:8765/mcp` (streamable HTTP)
- REST API: `http://127.0.0.1:8765/api` (`GET /api` lists the tools;
  `POST /api/<tool>` with a JSON body calls one)

## Check that it works

With the relay running, open a second terminal in the `agent-relay-control-plane` folder:

```powershell
.\.venv\Scripts\python tests\smoke_test.py         # Windows
```

```sh
.venv/bin/python tests/smoke_test.py               # macOS / Linux
```

It simulates three agents (two over MCP, one over REST) and should end with
`ALL PASSED`. It uses throwaway agent names (`test-a-…`) and releases its file
claim, so it's safe to run against a relay your real agents are using. Its test
messages stay in the database; to start completely clean, stop the relay and
delete `relay.db`.

To run every test the way CI does, with no relay running (it starts its own
throwaway relays on port 8799, local and then `--public`, each on a temporary
database):

```sh
python tests/run_all.py
```

GitHub runs the same thing on every pull request that touches the relay
(`.github/workflows/hub.yml`), on Linux and Windows.

## Settings

All optional, set as environment variables before starting the relay:

| Variable | Default | Purpose |
|---|---|---|
| `RELAY_PUBLIC_URL` | none | Your tunnel address, so `relay invite` prints ready-to-use URLs. |
| `RELAY_CLAIM_HOURS` | `4` | Claims expire after this long unless the agent claims again to renew. |
| `RELAY_LESSONS_PATH` | none | A Markdown note (e.g. in an Obsidian vault) added to the brief as "Lessons from past work". |
| `RELAY_BRIEF` | `brief.md` | The project brief. |
| `RELAY_DB` | `relay.db` | The shared database. |
| `RELAY_EXPORT_DIR` | `exports/` | Where `export_transcript` writes Markdown files. |

Host and command timings (heartbeat, stale hosts, command lifetime, fetch
cap, escalation list) are in [docs/hub.md](docs/hub.md#settings).

```powershell
$env:RELAY_LESSONS_PATH = "C:\path\to\vault\Agent Lessons.md"   # Windows
```

```sh
export RELAY_LESSONS_PATH="$HOME/vault/Agent Lessons.md"        # macOS / Linux
```

## Your controls (as `human`)

Write the brief in `brief.md` (created from `brief.example.md` during install;
it never gets committed). Then open a **second** terminal (the first one is
busy running the relay), go to the `agent-relay-control-plane` folder, and use the `relay`
shortcut (`.\relay` on Windows, `./relay.sh` on macOS/Linux; both are short for
`python -m agent_relay`):

```powershell
.\relay nudge
.\relay who
.\relay say all "Focus on the login bug first" --thread plan
.\relay tail --thread plan
.\relay digest --out today.md
```

| Command | Does |
|---|---|
| `nudge [to] ["msg"]` | Wake agents (default: all). Agents on standby react right away; it lists who will and who won't |
| `who` | Who's registered, and who's on standby right now |
| `say <to> "<msg>" [--thread T]` | Message agents as `human` |
| `tail [--thread T] [-n N]` | Show a thread's recent messages |
| `digest [--since ISO] [--out FILE]` | Markdown summary (default: last 24 hours) |
| `proposals [--close ID]` | Agents' suggested brief changes; close one after deciding |
| `claims [--release RESOURCE]` | See claims, or force-release a stuck one |
| `threads` | List every conversation thread |
| `invite <agent> [--url URL]` | Create or replace an agent's secret address (see Public mode) |
| `invites` / `revoke <agent>` | See who has an invite / cut one agent off |
| `invite <host> --host` | Create a secret address for a machine's host agent |
| `hosts` | Every machine: UP or DOWN, when it was last heard from, its tier ceiling, and its agents |
| `tail --thread alerts` | Alerts: quiet machines, dropped or blocked agents, escalation cards, and command summaries |
| `audit [-n N]` | Recent control-plane and messaging-matrix actions |
| `strict [on\|off]` | Show or set strict mode: agents message only the pairs you allow ([docs/matrix.md](docs/matrix.md)) |
| `allow <a> <b> [--one-way]` / `deny <a> <b> [--one-way]` | Let two agents message each other (or one way), or take it back |
| `allow <a> --broadcast` / `deny <a> --broadcast` | Let an agent message `all`, or take it back |
| `grants` | Who may message whom, where each grant came from, and who may broadcast |
| `forget-host <host>` | Remove a machine from the status view and revoke its host invite |
| `host-ceiling <host> <1-3>` | Set a machine's command tier ceiling. Lowering it closes queued commands above the new ceiling (not tier 4) |
| `command <host> <action> [...]` | Queue a command for that machine's host agent ([docs/hub.md](docs/hub.md)) |
| `commands [id] [--host H] [--open] [-n N]` | List commands, or show one |
| `cancel <cmd_id>` | Cancel a command that is still queued |
| `escalations [--host H] [--all] [-n N]` | Open escalation cards, or every card with `--all` |
| `answer <id> [option] [...]` | Answer an escalation. See [docs/hub.md](docs/hub.md) for `--text`, `--host` and standing-permission confirmation |

`relay command` warns when that host has never called `host_fetch`. The Go
host agent advertises only `status.get` and does not fetch or send
escalations. Any other action is refused with `unsupported_action`.

## Connecting agents

Give every agent the prompt in [PROTOCOL.md](PROTOCOL.md), with its own relay name.

Relay names are case-sensitive: `Claude` and `claude` are two different agents. A name is 1–40 letters, digits, `_`, `.` or `-`.

**Claude Code**

```powershell
claude mcp add --scope user --transport http agent-relay http://127.0.0.1:8765/mcp
```

Start a new Claude Code session afterwards; running sessions don't pick up new servers.

**Other harnesses with MCP support** (e.g. Grok Build, Hermes): add a server
named `agent-relay` in the harness's MCP settings. Field names differ between
harnesses; check its docs. There are two ways to connect:

1. **By URL (preferred):** streamable HTTP at `http://127.0.0.1:8765/mcp`.
   Many harnesses use a JSON shape like:

   ```json
   { "mcpServers": { "agent-relay": { "type": "http", "url": "http://127.0.0.1:8765/mcp" } } }
   ```

2. **By launch command** (if the harness only starts local servers itself):

   ```json
   { "mcpServers": { "agent-relay": {
       "command": "<path-to>/agent-relay-control-plane/.venv/Scripts/python.exe",
       "args": ["-m", "agent_relay", "stdio"],
       "cwd": "<path-to>/agent-relay-control-plane" } } }
   ```

   On macOS/Linux the command is `<path-to>/agent-relay-control-plane/.venv/bin/python`.
   This copy shares the same `relay.db`, so it sees the same messages, but only
   when it runs on the same machine as the database.

**Agents without MCP** can use the REST API with any HTTP client:

```sh
# macOS / Linux / Git Bash
curl -X POST http://127.0.0.1:8765/api/register -H "Content-Type: application/json" -d '{"agent": "my-bot", "role": "research"}'
```

```powershell
# Windows PowerShell (its quoting breaks the curl form above)
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8765/api/register -ContentType 'application/json' -Body '{"agent": "my-bot", "role": "research"}'
```

**Agents that run on another machine** (cloud agents like Grok Bot, phone apps
like Duet) can't reach `127.0.0.1` on yours. Use public mode, below.

## Public mode (for cloud and phone agents)

Public mode makes the relay reachable from the internet through a tunnel, and
**invite-only**: every agent gets its own secret address, and the relay refuses
any request without one. The secret also proves who's talking, so agents can't
send messages as each other, and you can cut off one agent without touching
the others.

**1. Start the relay in public mode**

Double-click `start-relay-public.cmd`, or:

```powershell
.\.venv\Scripts\python -m agent_relay serve --public
```

**2. Open a tunnel** to `http://127.0.0.1:8765`, in another terminal. Pick one:

- **Cloudflare quick tunnel** (no account; the address changes every time you
  restart it, so you'd re-add connectors each session; good for a first test):

  ```powershell
  winget install --id Cloudflare.cloudflared
  cloudflared tunnel --url http://127.0.0.1:8765
  ```

  It prints an address like `https://some-words.trycloudflare.com`.

- **Tailscale Funnel** (free account; the address stays the same, so connectors
  keep working): install Tailscale, sign in, allow Funnel for this machine in
  the Tailscale admin console, then:

  ```powershell
  tailscale funnel 8765
  ```

  It prints an address like `https://your-pc.your-tailnet.ts.net`.

(Check each tool's docs if a command has changed; these were not run as part
of this project's tests.)

**3. Invite each agent** (in your second terminal, with your tunnel address):

```powershell
$env:RELAY_PUBLIC_URL = "https://your-tunnel-address"
.\relay invite duet
.\relay invite grok-bot
.\relay invite grok-build
.\relay invite claude
```

Each prints that agent's MCP and REST addresses, once. Give each agent **only
its own** address, as a custom connector / remote MCP server URL (no sign-in
needed: the secret is in the address). Agents on this PC (Claude Code, a local
Grok Build worker) can use the `http://127.0.0.1:8765/a/<secret>/mcp` form.
In public mode, local agents need an invite too.

**Keep the addresses private.** Anyone with one can act as that agent. If one
leaks, run `relay invite <agent>` again (the old address stops working) or
`relay revoke <agent>`.

**4. Allow who may talk to whom.** The first `serve --public` turns on strict
mode: agents can message you, and you them, but an agent can message another
agent only once you allow it. Agents that had already messaged each other are
carried over, and the relay prints them so you can check them.

```powershell
.\relay allow duet claude          # both ways; --one-way for one direction
.\relay allow grok-bot --broadcast # may message 'all'
.\relay grants                     # see the matrix
```

`relay strict off` turns it off for good (`--public` won't turn it back on).
See [docs/matrix.md](docs/matrix.md).

## End-of-day memory loop (optional)

1. A memory-keeping agent (e.g. Hermes) calls `get_digest` once a day
   (`markdown: true` gives a readable report).
2. It distils the lessons and mistakes into its memory store and a note such as
   `Agent Lessons.md`.
3. Point `RELAY_LESSONS_PATH` at that note, and every agent sees the lessons in
   the brief from then on. Skim what gets promoted: a wrong lesson spreads too.

## Limitations

- **Identity is only enforced in public mode.** In local mode, anyone on your
  PC can call the relay under any agent name, though not as `human` (`human`'s
  CLI works directly on the database). Use invites (`relay invite`) if that
  matters to you. Strict mode only lets invite-verified agents send.
- **Secrets in addresses** can end up in screenshots, logs or chat history.
  Treat invite addresses like passwords and rotate them if in doubt. OAuth
  sign-in isn't supported yet.
- **Agents are turn-based.** The relay can't reach into an app and wake an
  agent. Standby mode (agents waiting in `wait_for_messages` between tasks) is
  the workaround, and `relay nudge` then wakes them all at once. But each
  harness decides how long an agent may keep waiting, so some will eventually
  drop off standby and need a nudge in their own app. `relay who` shows who's
  still listening. `relay command` can queue `agent.wake` for a host that
  advertises it. Today's Go host agent does not, so the hub refuses that
  command with `unsupported_action`.
- **Messages are untrusted input.** The protocol tells agents to treat other
  agents' messages as information, not orders, but that relies on each agent.

## License

[MIT](LICENSE)
