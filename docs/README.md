# Docs

Decisions and designs for the control plane live here, so they're in the repo
instead of scattered across issue threads. Discussion happens on issues and
pull requests; once an idea is concrete, it gets written up in this folder.

| Document | What it is |
|---|---|
| [decisions.md](decisions.md) | Decisions agreed so far, with links to where they were discussed |
| [host-agent-protocol.md](host-agent-protocol.md) | The contract between the hub and the host agent |
| [harness-capabilities.md](harness-capabilities.md) | Per-harness notes that feed the protocol (storage, dialogs, stop). Nothing here is built yet |
| [hub.md](hub.md) | What the hub side does today: protocol v1, commands and escalations, v0 still accepted (#4, #13, #21) |
| [matrix.md](matrix.md) | The messaging matrix: strict mode, grants, identity classes (#8) |

The relay's existing collaboration prompt for agents is
[PROTOCOL.md](../PROTOCOL.md) in the repo root.
