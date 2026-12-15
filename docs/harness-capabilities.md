# Harness capabilities (v0 notes)

**Status:** working notes feeding the protocol spec — nothing here is
built yet.

**Provenance:** distilled from HerdrDroid 2.2.16 (MIT,
github.com/BillJr99/HerdrDroid) — its README, `docs/question-cards.md`,
`docs/refusals.md`, and `app/src/main/assets/transcript.py` —
cross-checked against herdr 0.9.5 CLI docs. These are observations of
agent behavior, not copied code. HerdrDroid spent a month of empirical
work learning where twelve agents keep their state and how their dialogs
behave; this note harvests what the control plane can reuse.

## 1. What we reuse — and what we deliberately don't

HerdrDroid is an SSH phone client, so nearly all its machinery reads
**terminal screens**: 8 MB of Kotlin parsing ANSI frames, digest-checked
before every keypress. Our host agent doesn't need that layer, because
its two actuation paths are structured by construction:

- **herdr driver:** herdr's socket API already reports agent state
  (`working / idle / blocked`), delivers state-gated prompts, and
  refuses input into a blocked agent. herdr did the screen parsing for
  us.
- **headless driver:** one-shot runs (`claude -p`, `codex exec`,
  `opencode run`) give structured stdout with no TUI at all.

**Invariant: the host agent never attaches to an interactive TUI.**
"Connecting to a harness directly" means using its programmatic
interface, not inhabiting its terminal UI — that is the difference
between us and HerdrDroid, which parses screens only because SSH+herdr
hands it nothing but the terminal. Verified on-machine: `codex exec`
runs non-interactively with `resume`/`fork`/`review`. Documented:
`claude -p --output-format stream-json` (with `--resume`,
`--permission-prompt-tool`), `opencode run`. Even approvals exist as
structured surfaces there: Claude Code routes permission requests
through an MCP tool, which is our escalation card as an RPC.

What we harvest from HerdrDroid: the per-harness facts below — storage
locations, turn semantics, dialog behavior — which feed our status
schema, escalation cards, and stop semantics. What we leave behind:
screen parsing, per-dialog key sequences, and occupant verification.
If the control plane ever grows a pane-reader driver, HerdrDroid's
screen library (`app/src/test/resources/screens/<agent>/`) is the
reference corpus.

## 2. State and storage, per harness

| Harness | herdr kind | Transcript store (user home) | Format |
|---|---|---|---|
| Claude Code | `claude` | `~/.claude/projects/<project-slug>/<session>.jsonl` (+ `subagents/agent-*.jsonl`) | JSONL |
| Codex | `codex` | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | JSONL |
| Grok CLI | `grok` | `~/.grok/sessions/<quoted-cwd>/<id>/chat_history.jsonl` + `updates.jsonl` (tool calls) + `rewind_points.jsonl` | JSONL |
| Copilot CLI | `copilot` | `~/.copilot/session-state/<id>/events.jsonl` | JSONL |
| OpenCode | `opencode` | `~/.local/share/opencode/opencode.db` (+ XDG variants) | SQLite |
| Hermes | `hermes` | `~/.hermes/state.db` | SQLite |
| pi | `pi` | `~/.pi/agent/sessions/<date>/*.jsonl` | JSONL |
| Oh My Pi | `omp` | `~/.omp/agent/sessions/...` (same schema as pi) | JSONL |
| Kiro CLI | `kilo`/kiro | `~/.kiro/sessions/cli/<id>.json` → `<id>.jsonl` | JSON |
| Mistral Vibe | `vibe` | `~/.vibe/logs/session/unified/<sid>/meta.json` + records; `active/*.lock.json` marks live | JSON |
| Muse Code | (state only) | `~/.local/share/muse/session-index.db` + `runtime/muse/sessions/*.json` | SQLite + JSON |
| Antigravity | `antigravity-cli` | conversations via `conversation_summaries.db` → `conversations/<id>.db` | SQLite |

Uses for us: chat/tail features later (read transcripts instead of
screens), `since`/staleness signals, and session listing. Note the
herdr "self-report" integrations (pi, OpenCode, Kimi, OMP report their
own state to herdr) — the same pattern could let harnesses enrich their
own registry entries on our relay later.

## 3. Interaction semantics, per harness

| Harness | Input mid-turn? | Interrupt | Question keys | Standing-permission options | Usage |
|---|---|---|---|---|---|
| Claude Code | queues; `Ctrl+B` backgrounds a running task | Esc | arrows + Enter (Esc offered) | ~1 per approval card | `/usage` |
| Codex | **yes** (verified empty composer, then submit) | Esc | its own letter shortcuts; arrows for pickers | 1–2 | `/status` |
| Grok | queues; shortcut backgrounds | `Ctrl+C` (its Esc opens scrollback) | mixed: letters for plan/trust, arrows otherwise | 1–2 | `/usage` |
| Copilot CLI | queues | Esc | arrows + Enter, Esc | 1–2 | `/usage` |
| OpenCode | queues; interrupt is **Esc twice** (first arms) | Esc ×2 | ←/→ + Enter, Esc | 1 | none |
| Hermes | queues | `Ctrl+C` | arrows + Enter; Space toggles in clarify batches | 2 on dangerous-command card | `/usage` |
| Antigravity | queues; shortcut backgrounds | Esc | arrows + Enter | up to 2 | `/usage` |
| Kiro CLI | queues | `Ctrl+C` | arrows + Enter | up to 3 on trust pages | none |
| Mistral Vibe | queues | Esc | Enter/Esc; arrows elsewhere | 2 | none |
| pi | queues | Esc | arrows + Enter | up to 3 on project trust | none |
| Oh My Pi | queues | Esc | arrows + Enter | 0 so far | none |
| Muse Code | queues | Esc | its letter shortcuts, Esc | 1–2 | `muse usage --json` (headless — no pane input) |

Card-kind counts (HerdrDroid's tested library): Claude 15, Codex 10,
Grok 9, Copilot 6, OpenCode 5, Hermes 7, Muse 4, Kiro/Vibe 3 each,
Antigravity/pi/OMP 2 each — 84 dialog kinds total, each with option
counts, answer keys, and standing-permission flags.

### 3b. Headless surfaces (direct mode)

Direct connection uses the harness's non-interactive interface. Known
state, per harness — `verified` means confirmed on a machine here,
`documented` means upstream docs, `to verify` means assume nothing yet:

| Harness | Headless surface | Structured events | Status |
|---|---|---|---|
| Codex | `codex exec` (+ `resume`, `fork`, `review`) | config.toml, stream output | verified |
| Claude Code | `claude -p --output-format stream-json`, `--resume`, `--permission-prompt-tool` | stream-json, hooks | documented |
| OpenCode | `opencode run` | — | documented |
| Grok / Copilot / Kiro / Vibe / pi / OMP / Muse / Antigravity | to verify | — | to verify |

The residue: a harness with **no** headless surface and no MCP support,
on a host with no herdr, is **out of scope** for the host agent — it
shows as `state: unknown` with `driver: external`, visible but not
driven (or driven only under herdr, which does the parsing). Admitting
a TUI-only harness to direct mode would import HerdrDroid's entire
per-version parsing tax; if that decision is ever made, its screen
library (`app/src/test/resources/screens/<agent>/`) is the fixture
corpus to start from.

## 4. Protocol implications

1. **`agent.stop` should be two actions.** HerdrDroid's Stop keys are
   turn-level interrupts (Esc, Esc×2, Ctrl+C). Terminating the process
   is a different act with different blast radius. Spec gets
   `agent.interrupt` (tier 2 — ends the current turn) and
   `agent.stop` (tier 3 — ends the process).
2. **Turn-injection capability flag.** Codex accepts verified mid-turn
   input; Claude/Grok/Antigravity can background then accept; the rest
   queue until idle. The status report gains optional
   `accepts_mid_turn_input` so the hub can decide send-now vs. queue
   without harness-specific knowledge.
3. **`risk: "standing-permission"` is validated by the data.** Nearly
   every approval card has 1–3 options that grant lasting authority.
   The escalation schema's risk flag is not paranoia; it's the common
   case.
4. **Refusal vocabulary.** HerdrDroid's `docs/refusals.md` keeps a
   registry of every "did not send" reason, with a build check that
   fails when an unexplained one appears. Our outcome codes
   (`rejected` / `unsupported` / `failed` / `submitted-unknown`)
   should stay that disciplined: a closed set, extended deliberately.
5. **Usage limits are a later, cheap feature.** Where they exist they're
   a slash command (or Muse's headless CLI flag). Never typed into a
   pane; run headless and parsed. Not v0.
6. **Self-report as an extension path.** herdr lets agents report their
   own state without herdr changes. The same hook — an agent enriching
   its own registry entry — is worth leaving open in the spec rather
   than designing now.
