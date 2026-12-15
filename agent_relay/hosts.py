"""Control plane, hub side (v0): hosts, heartbeats, status, drop-off alerts, audit log.

PROVISIONAL: message shapes here are placeholders until the hub <-> host agent
spec (docs/host-agent-protocol.md, issue #2) settles. Everything is kept in this
module, separate from the relay core, so it can change without touching the
core. v0 is visibility only: the hub records what host agents report and alerts
the human; it sends no commands.

A host agent connects with its own host invite (relay invite <host-name> --host),
calls host_register once, then host_heartbeat every HEARTBEAT_EVERY seconds with the
state of each agent on that machine. A host that misses heartbeats for
RELAY_HOST_STALE_SECONDS is marked down and the human is alerted.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from .core import NAME_RE, RelayError, _db, _rows, now, revoke_invite

PROTOCOL_VERSION = 0  # provisional; the spec will define the real envelope
HEARTBEAT_EVERY = int(os.environ.get("RELAY_HEARTBEAT_SECONDS", "30"))
STALE_SECONDS = int(os.environ.get("RELAY_HOST_STALE_SECONDS", "90"))
ALERT_THREAD = "alerts"
ALERT_SENDER = "relay"

# Agent states a host agent may report (provisional; herdr's are a subset).
AGENT_STATES = ("working", "standby", "blocked", "idle", "done", "dropped", "unknown")
# Action tiers from #1, lowest to highest authority. Only "view" exists in v0.
TIERS = ("view", "prompt", "wake", "spawn", "stop")

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    name TEXT PRIMARY KEY, platform TEXT, agent_version TEXT,
    registered_at TEXT, last_seen TEXT, status TEXT DEFAULT 'up');
CREATE TABLE IF NOT EXISTS host_agents (
    host TEXT, agent TEXT, harness TEXT, state TEXT, detail TEXT,
    updated_at TEXT, PRIMARY KEY (host, agent));
CREATE TABLE IF NOT EXISTS host_invites (
    name TEXT PRIMARY KEY, created_at TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT, action TEXT,
    tier TEXT, target TEXT, result TEXT, detail TEXT);
"""


def _con():
    con = _db()
    con.executescript(SCHEMA)
    return con


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _check_version(v) -> None:
    if v != PROTOCOL_VERSION:
        raise RelayError(f"Unsupported protocol version {v!r}; this hub speaks "
                         f"v{PROTOCOL_VERSION}.")


# ---------------------------------------------------------------- audit

def audit(con, actor: str, action: str, tier: str = "view", target: str = "",
          result: str = "ok", detail: str = "") -> None:
    """Record one action. Every control verb will go through here."""
    if tier not in TIERS:
        raise RelayError(f"tier must be one of {TIERS}")
    con.execute("INSERT INTO audit_log (at, actor, action, tier, target, result, detail) "
                "VALUES (?,?,?,?,?,?,?)", (now(), actor, action, tier, target, result, detail))


def audit_refusal(actor: str | None, action: str, target: str, reason: str) -> None:
    """Record a refused host call. Unauthorized attempts are what the log is for."""
    with _con() as con:
        audit(con, actor or "unverified", action, target=target or "",
              result="refused", detail=reason[:300])


def list_audit(limit: int = 50) -> list[dict]:
    with _con() as con:
        rows = _rows(con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                                 (max(1, min(limit, 1000)),)))
    return rows[::-1]


# ---------------------------------------------------------------- alerts

def _alert(con, text: str) -> None:
    """Tell the human: a message in the 'alerts' thread, plus the hub's console."""
    con.execute("INSERT INTO messages (sender, recipients, thread, body, created_at) "
                "VALUES (?,?,?,?,?)", (ALERT_SENDER, "human", ALERT_THREAD, text, now()))
    print(f"[alert {now()}] {text}", flush=True)


# ---------------------------------------------------------------- host invites
# A host uses an ordinary relay invite, marked as a host invite, so an agent's
# invite can't be used to pose as a machine.

def mark_host_invite(host: str) -> None:
    with _con() as con:
        con.execute("INSERT OR REPLACE INTO host_invites VALUES (?,?)", (host, now()))
        audit(con, "human", "host_invite", target=host)


def unmark_host_invite(host: str) -> None:
    with _con() as con:
        if con.execute("DELETE FROM host_invites WHERE name=?", (host,)).rowcount:
            audit(con, "human", "host_invite_removed", target=host)


def is_host_invite(host: str) -> bool:
    with _con() as con:
        return con.execute("SELECT 1 FROM host_invites WHERE name=?",
                           (host,)).fetchone() is not None


# ---------------------------------------------------------------- host agent calls

def host_register(host: str, platform: str = "", agent_version: str = "",
                  v: int = PROTOCOL_VERSION) -> dict:
    """A host agent announces itself. Safe to call again after a restart."""
    _check_version(v)
    if not NAME_RE.match(host):
        raise RelayError("Host name must be 1-40 letters, digits, '_', '.', '-'.")
    if not is_host_invite(host):
        raise RelayError(f"'{host}' has an agent invite, not a host invite. The human "
                         f"creates host invites with: relay invite {host} --host")
    with _con() as con:
        old = con.execute("SELECT status FROM hosts WHERE name=?", (host,)).fetchone()
        con.execute(
            """INSERT INTO hosts (name, platform, agent_version, registered_at, last_seen, status)
               VALUES (?,?,?,?,?, 'up')
               ON CONFLICT(name) DO UPDATE SET platform=excluded.platform,
               agent_version=excluded.agent_version, last_seen=excluded.last_seen,
               status='up'""",
            (host, platform, agent_version, now(), now()))
        audit(con, host, "host_register", target=host,
              detail=f"platform={platform} agent_version={agent_version}")
        if old and old["status"] == "down":
            _alert(con, f"Host '{host}' is back (re-registered).")
    return {"v": PROTOCOL_VERSION, "registered": host,
            "heartbeat_every_seconds": HEARTBEAT_EVERY,
            "stale_after_seconds": STALE_SECONDS}


def host_heartbeat(host: str, agents: list | None = None,
                   v: int = PROTOCOL_VERSION) -> dict:
    """Report that the host is alive and the state of each agent on it.

    agents: [{"agent": "claude-code", "harness": "claude-code",
              "state": "working", "detail": "optional text"}, ...]
    The list replaces the previous one: an agent left out is no longer on the host.
    """
    _check_version(v)
    agents = agents or []
    if not isinstance(agents, list):
        raise RelayError("agents must be a list of objects.")
    clean, seen = [], set()
    for a in agents:
        if not isinstance(a, dict) or not a.get("agent"):
            raise RelayError('Each agent needs at least {"agent": "<name>", "state": "..."}.')
        state = a.get("state", "unknown")
        if state not in AGENT_STATES:
            raise RelayError(f"state must be one of {AGENT_STATES}, got {state!r}.")
        name = str(a["agent"])[:80]
        if name in seen:
            raise RelayError(f"Agent '{name}' is listed twice in one heartbeat. "
                             "Report each agent once.")
        seen.add(name)
        clean.append((name, str(a.get("harness", ""))[:80], state,
                      str(a.get("detail", ""))[:500]))

    with _con() as con:
        row = con.execute("SELECT status FROM hosts WHERE name=?", (host,)).fetchone()
        if row is None:
            raise RelayError(f"Host '{host}' is not registered. Call host_register first.")
        if row["status"] == "down":
            _alert(con, f"Host '{host}' is back (heartbeat resumed).")
        con.execute("UPDATE hosts SET last_seen=?, status='up' WHERE name=?", (now(), host))

        before = {r["agent"]: r["state"] for r in con.execute(
            "SELECT agent, state FROM host_agents WHERE host=?", (host,))}
        for name, harness, state, _ in clean:
            if state == "dropped" and before.get(name) != "dropped":
                _alert(con, f"Agent '{name}' ({harness or 'unknown harness'}) on host "
                            f"'{host}' dropped off.")
            if state == "blocked" and before.get(name) != "blocked":
                _alert(con, f"Agent '{name}' on host '{host}' is blocked and may need you.")
        con.execute("DELETE FROM host_agents WHERE host=?", (host,))
        con.executemany("INSERT INTO host_agents VALUES (?,?,?,?,?,?)",
                        [(host, n, h, s, d, now()) for n, h, s, d in clean])
    return {"v": PROTOCOL_VERSION, "ok": True,
            "next_heartbeat_in_seconds": HEARTBEAT_EVERY}


# ---------------------------------------------------------------- hub side

def check_dropoffs() -> list[str]:
    """Mark hosts that missed heartbeats as down and alert once per drop.
    Returns the names newly marked down. Called periodically by the server
    and by 'relay hosts'."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS)
    newly_down = []
    with _con() as con:
        for h in con.execute("SELECT name, last_seen FROM hosts WHERE status='up'").fetchall():
            if _parse(h["last_seen"]) < cutoff:
                con.execute("UPDATE hosts SET status='down' WHERE name=?", (h["name"],))
                # Still calling, but its heartbeats are being refused? Say so,
                # rather than implying the machine went quiet.
                refused = con.execute(
                    "SELECT detail FROM audit_log WHERE actor=? AND target=? "
                    "AND action='host_heartbeat' AND result='refused' AND at>? "
                    "ORDER BY id DESC LIMIT 1",
                    (h["name"], h["name"], h["last_seen"])).fetchone()
                if refused:
                    audit(con, "hub", "host_marked_down", target=h["name"],
                          detail=f"heartbeats refused since {h['last_seen']}")
                    _alert(con, f"Host '{h['name']}' is still calling, but its heartbeats "
                                f"are being refused, so it's marked down (last accepted "
                                f"{h['last_seen']}). Latest reason: {refused['detail']}")
                else:
                    audit(con, "hub", "host_marked_down", target=h["name"],
                          detail=f"no heartbeat since {h['last_seen']}")
                    _alert(con, f"Host '{h['name']}' stopped sending heartbeats "
                                f"(last seen {h['last_seen']}). Its agents may be down too.")
                newly_down.append(h["name"])
    return newly_down


def list_hosts() -> list[dict]:
    """Every host, whether it's up, when it was last heard from, and its agents."""
    with _con() as con:
        hosts = _rows(con.execute("SELECT * FROM hosts ORDER BY name"))
        for h in hosts:
            h["agents"] = _rows(con.execute(
                "SELECT agent, harness, state, detail, updated_at FROM host_agents "
                "WHERE host=? ORDER BY agent", (h["name"],)))
    return hosts


def forget_host(host: str) -> bool:
    """Human only: remove a host from the status view and cut it off. Its host
    invite is revoked, so it can't re-register; to bring the machine back, create
    a new one (relay invite <host> --host). The audit log keeps its history."""
    with _con() as con:
        gone = con.execute("DELETE FROM hosts WHERE name=?", (host,)).rowcount > 0
        con.execute("DELETE FROM host_agents WHERE host=?", (host,))
        was_host = con.execute("DELETE FROM host_invites WHERE name=?",
                               (host,)).rowcount > 0
        if gone or was_host:
            audit(con, "human", "forget_host", target=host,
                  detail="host invite revoked" if was_host else "")
    if was_host:
        revoke_invite(host)
    return gone or was_host


def run_watchdog(stop_event, every: float = 15.0) -> None:
    """Background loop for the HTTP server: check for dropped hosts periodically."""
    while not stop_event.wait(every):
        try:
            check_dropoffs()
        except Exception as e:  # keep the watchdog alive
            print(f"[watchdog] {e}", flush=True)
