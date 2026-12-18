"""Control plane, hub side: hosts, heartbeats, status, drop-off alerts, audit log.

Speaks protocol v1 (docs/host-agent-protocol.md) and still accepts v0, so host
agents can upgrade one at a time (spec section 8). Each reply mirrors the
request's `v`: a v0 caller gets v0 fields and flat string errors, a v1 caller
gets v1 fields and structured errors. Everything is kept in this module,
separate from the relay core, so it can change without touching the core. The
hub is visibility only so far: it records what host agents report and alerts
the human; it sends no commands.

A host agent connects with its own host invite (relay invite <host-name> --host),
calls host_register once, then host_heartbeat every HEARTBEAT_EVERY seconds with the
state of each agent on that machine. A host that misses heartbeats for
RELAY_HOST_STALE_SECONDS is marked down and the human is alerted.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from .core import HUMAN, NAME_RE, RelayError, _db, _rows, list_agents, now, revoke_invite

PROTOCOL_VERSION = 1           # the newest version this hub speaks
SUPPORTED_VERSIONS = (0, 1)    # v0 stays until no v0 host agents are left (#13)
HEARTBEAT_EVERY = int(os.environ.get("RELAY_HEARTBEAT_SECONDS", "30"))
STALE_SECONDS = int(os.environ.get("RELAY_HOST_STALE_SECONDS", "90"))
ALERT_THREAD = "alerts"
ALERT_SENDER = "relay"

# Agent states a host agent may report (spec section 4).
AGENT_STATES = ("working", "standby", "blocked", "idle", "done", "dropped", "unknown")
# Authority tiers (spec section 5). Only tier 1 is used until commands exist.
TIERS = {1: "view", 2: "interact", 3: "lifecycle", 4: "human-only"}
# Audit rows written before v1 used names; they're mapped when read, never
# rewritten, because the audit log is append-only.
_OLD_TIER_NAMES = {"view": 1, "prompt": 2, "wake": 2, "spawn": 3, "stop": 3}
LIST_LIMIT, ITEM_LIMIT = 50, 80  # caps for drivers / actions lists
# Labels say where a host runs. Only these keys are stored; others are ignored,
# so a newer host agent can send more without being refused. Values are refused,
# not cut, when too long: a shortened label would name the wrong place.
LABEL_KEYS = ("node", "namespace", "workload")
LABEL_VALUE_LIMIT = 253  # a full DNS name, e.g. a Kubernetes node name


class HostError(RelayError):
    """A refused host call, with a spec error code (section 8) and HTTP status."""

    def __init__(self, code: str, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, extra


def error_status(e: RelayError) -> int:
    return e.status if isinstance(e, HostError) else 400


def error_body(e: RelayError, v) -> dict:
    """v0 callers get the flat string they already parse; everyone else
    (v1, or a version this hub doesn't speak) gets the structured form."""
    if type(v) is int and v == 0:
        return {"error": str(e)}
    code = e.code if isinstance(e, HostError) else "bad_request"
    extra = e.extra if isinstance(e, HostError) else {}
    return {"error": {"code": code, "message": str(e), **extra}}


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
CREATE TABLE IF NOT EXISTS schema_versions (
    component TEXT PRIMARY KEY, version INTEGER);
"""

# The hub's default tier ceiling for hosts whose own ceiling is unset (NULL).
# Kept out of the stored rows on purpose, so changing it later needs no data
# migration. The human raises it per host (relay invite --host) once commands
# exist; it is never derived from the actions a host advertises (#13).
DEFAULT_TIER_CEILING = 1

# Hub schema migrations, applied in order. Rules, so an older hub can still run
# on a migrated database (rollback = run the previous version):
#  - additive only: new tables, or new nullable columns;
#  - never add a column to a table an older hub inserts into without naming
#    its columns. host_agents is one (INSERT INTO host_agents VALUES (...)),
#    so per-agent additions go in host_agent_meta instead.
MIGRATIONS = {
    1: [  # spec v1 (#13)
        ("hosts", "drivers", "TEXT"),          # JSON list
        ("hosts", "actions", "TEXT"),          # JSON list
        ("hosts", "tier_ceiling", "INTEGER"),  # NULL = DEFAULT_TIER_CEILING
        ("audit_log", "actor_class", "TEXT"),  # human / agent / host / hub
        # updated_at is the heartbeat that wrote the row; a row counts only
        # while it matches host_agents.updated_at, so rows from before a
        # rollback are ignored, even for agents the older hub kept.
        """CREATE TABLE IF NOT EXISTS host_agent_meta (
               host TEXT, agent TEXT, since TEXT, accepts_mid_turn_input INTEGER,
               updated_at TEXT, PRIMARY KEY (host, agent))""",
    ],
    2: [  # labels
        ("hosts", "labels", "TEXT"),           # JSON object; NULL = none
    ],
    3: [  # commands & escalations (#21)
        """CREATE TABLE IF NOT EXISTS host_commands (
               id TEXT PRIMARY KEY,
               host TEXT NOT NULL,
               invite_hash TEXT NOT NULL,
               agent TEXT,
               action TEXT NOT NULL,
               tier INTEGER NOT NULL,
               args TEXT NOT NULL DEFAULT '{}',
               issued_by TEXT NOT NULL,
               issued_at TEXT NOT NULL,
               expires_at TEXT NOT NULL,
               state TEXT NOT NULL DEFAULT 'queued',
               delivered_at TEXT,
               completed_at TEXT,
               outcome TEXT,
               reason TEXT,
               detail TEXT,
               escalation_id TEXT,
               overdue_alerted_at TEXT)""",
        """CREATE INDEX IF NOT EXISTS idx_host_commands_host_state
               ON host_commands (host, state)""",
        """CREATE TABLE IF NOT EXISTS host_escalations (
               host TEXT NOT NULL,
               escalation_id TEXT NOT NULL,
               invite_hash TEXT NOT NULL,
               agent TEXT NOT NULL,
               kind TEXT NOT NULL,
               text TEXT NOT NULL,
               options TEXT NOT NULL,
               ts TEXT,
               created_at TEXT NOT NULL,
               closed_at TEXT,
               close_reason TEXT,
               answered_by TEXT,
               answer_command_id TEXT,
               PRIMARY KEY (host, escalation_id))""",
        """CREATE INDEX IF NOT EXISTS idx_host_escalations_host_agent
               ON host_escalations (host, agent)""",
        ("hosts", "last_fetch_at", "TEXT"),    # UTC ISO-8601; NULL until first host_fetch
    ],
}
SCHEMA_VERSION = max(MIGRATIONS)


def _version(con) -> int:
    row = con.execute("SELECT version FROM schema_versions WHERE component='hub'").fetchone()
    return row[0] if row else 0


def migrate(con) -> int:
    """Bring the hub's tables up to SCHEMA_VERSION. Safe to run any number of
    times, and from several processes at once. Returns the version reached."""
    if _version(con) >= SCHEMA_VERSION:
        return _version(con)
    con.execute("BEGIN IMMEDIATE")  # one migrator at a time; others wait, then see it done
    try:
        current = _version(con)
        for version in range(current + 1, SCHEMA_VERSION + 1):
            for step in MIGRATIONS[version]:
                if isinstance(step, str):
                    con.execute(step)
                    continue
                table, column, kind = step
                have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            con.execute("INSERT OR REPLACE INTO schema_versions VALUES ('hub', ?)", (version,))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return _version(con)


def _con():
    con = _db()
    con.executescript(SCHEMA)
    migrate(con)  # one cheap version read when already up to date
    return con


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _check_version(v) -> None:
    if type(v) is not int or v not in SUPPORTED_VERSIONS:
        raise HostError("unsupported_version",
                        f"Unsupported protocol version {v!r}; this hub speaks "
                        f"{', '.join(f'v{n}' for n in SUPPORTED_VERSIONS)}.",
                        versions=list(SUPPORTED_VERSIONS))


def _str_list(value, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise HostError("bad_request", f"{field} must be a list of strings.")
    if len(value) > LIST_LIMIT:
        raise HostError("bad_request", f"{field} may list at most {LIST_LIMIT} entries.")
    return [x[:ITEM_LIMIT] for x in value]


def _labels(value) -> dict:
    """Validate v1 register labels and keep only LABEL_KEYS. {} means none."""
    if not isinstance(value, dict):
        raise HostError("bad_request", "labels must be an object of strings.")
    out = {}
    for key in LABEL_KEYS:
        if key not in value:
            continue
        label = value[key]
        if not isinstance(label, str):
            raise HostError("bad_request", f"labels.{key} must be a string.")
        if len(label) > LABEL_VALUE_LIMIT:
            raise HostError("bad_request",
                            f"labels.{key} may be at most {LABEL_VALUE_LIMIT} characters.")
        out[key] = label
    return out


def _json_list(text):
    return json.loads(text) if text else None


# ---------------------------------------------------------------- audit

def _tier(value) -> int | str:
    """An audit row's tier as a number, whether it was written as one or as a
    pre-v1 name. Anything unrecognised is returned as stored."""
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        return int(value)
    return _OLD_TIER_NAMES.get(value, value)


def _actor_class(con, actor: str) -> str | None:
    """Which kind of identity acted (#8): human, hub, host or agent. None when
    the caller couldn't be identified at all."""
    if actor == HUMAN:
        return "human"
    if actor in ("hub", ALERT_SENDER):
        return "hub"
    if actor == "unverified":
        return None
    if con.execute("SELECT 1 FROM host_invites WHERE name=? UNION "
                   "SELECT 1 FROM hosts WHERE name=?", (actor, actor)).fetchone():
        return "host"
    return "agent"


def audit(con, actor: str, action: str, tier: int = 1, target: str = "",
          result: str = "ok", detail: str = "") -> None:
    """Record one action. Every control verb will go through here."""
    if tier not in TIERS:
        raise RelayError(f"tier must be one of {sorted(TIERS)}")
    con.execute("INSERT INTO audit_log (at, actor, actor_class, action, tier, target, "
                "result, detail) VALUES (?,?,?,?,?,?,?,?)",
                (now(), actor, _actor_class(con, actor), action, str(tier), target,
                 result, detail))


def audit_refusal(actor: str | None, action: str, target: str, reason: str) -> None:
    """Record a refused host call. Unauthorized attempts are what the log is for."""
    with _con() as con:
        audit(con, actor or "unverified", action, target=target or "",
              result="refused", detail=reason[:300])


def list_audit(limit: int = 50) -> list[dict]:
    with _con() as con:
        rows = _rows(con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                                 (max(1, min(limit, 1000)),)))
    for r in rows:
        r["tier"] = _tier(r["tier"])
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

def host_register(host: str, platform: str = "", agent_version: str = "", v: int = 0,
                  name: str = "", os: str = "", host_agent: str = "",
                  drivers: list | None = None, actions: list | None = None,
                  labels: dict | None = None) -> dict:
    """A host agent announces itself. Safe to call again after a restart.

    v1: {"v": 1, "name", "os", "host_agent", "drivers": [...], "actions": [...],
         "labels": {"node", "namespace", "workload"} (optional)}
    v0: {"v": 0, "platform", "agent_version"}

    labels left out keep the stored ones (older host agents don't send them),
    and so do labels whose keys are all unknown; labels sent replace them, and
    {} clears them.
    """
    _check_version(v)
    if not NAME_RE.match(host):
        raise HostError("bad_request",
                        "Host name must be 1-40 letters, digits, '_', '.', '-'.")
    if not is_host_invite(host):
        raise HostError("unauthorized",
                        f"'{host}' has an agent invite, not a host invite. The human "
                        f"creates host invites with: relay invite {host} --host", 403)
    if v >= 1:
        if not name:
            raise HostError("bad_request", "v1 host_register needs 'name'.")
        if name != host:
            raise HostError("unauthorized",
                            f"This invite belongs to host '{host}', not '{name}'.", 403)
        platform, agent_version = os, host_agent
        drivers_json = json.dumps(_str_list(drivers, "drivers"))
        actions_json = json.dumps(_str_list(actions, "actions"))
        labels_dict = None if labels is None else _labels(labels)
        if labels and not labels_dict:  # only unknown keys: keep, don't clear;
            labels_dict = None          # only {} itself clears
    else:  # a v0 host agent advertises neither; don't keep a newer one's lists
        drivers_json = actions_json = None
        labels_dict = None  # v0 has no labels: keep whatever is stored
    with _con() as con:
        old = con.execute("SELECT status FROM hosts WHERE name=?", (host,)).fetchone()
        con.execute(
            """INSERT INTO hosts (name, platform, agent_version, registered_at, last_seen,
                                  status, drivers, actions)
               VALUES (?,?,?,?,?, 'up', ?,?)
               ON CONFLICT(name) DO UPDATE SET platform=excluded.platform,
               agent_version=excluded.agent_version, last_seen=excluded.last_seen,
               status='up', drivers=excluded.drivers, actions=excluded.actions""",
            (host, platform, agent_version, now(), now(), drivers_json, actions_json))
        if labels_dict is not None:
            con.execute("UPDATE hosts SET labels=? WHERE name=?",
                        (json.dumps(labels_dict) if labels_dict else None, host))
        ceiling = con.execute("SELECT tier_ceiling FROM hosts WHERE name=?",
                              (host,)).fetchone()[0]
        audit(con, host, "host_register", target=host,
              detail=f"v={v} platform={platform} agent_version={agent_version}"
                     + (f" drivers={drivers_json} actions={actions_json}" if v >= 1 else "")
                     + (f" labels={json.dumps(labels_dict)}" if labels_dict is not None else ""))
        if old and old["status"] == "down":
            _alert(con, f"Host '{host}' is back (re-registered).")
    reply = {"v": v, "registered": host,
             "heartbeat_every_seconds": HEARTBEAT_EVERY,
             "stale_after_seconds": STALE_SECONDS}
    if v >= 1:
        reply["tier_ceiling"] = ceiling if ceiling is not None else DEFAULT_TIER_CEILING
        reply["versions"] = list(SUPPORTED_VERSIONS)
    return reply


def host_heartbeat(host: str, agents: list | None = None, v: int = 0) -> dict:
    """Report that the host is alive and the state of each agent on it.

    agents: [{"agent": "claude-code", "harness": "claude-code",
              "state": "working", "detail": "optional text",
              "accepts_mid_turn_input": true}, ...]   (last field optional)
    The list replaces the previous one: an agent left out is no longer on the host.
    The hub keeps each agent's `since` itself, from its own clock (spec section 4).
    """
    _check_version(v)
    agents = agents or []
    if not isinstance(agents, list):
        raise HostError("bad_request", "agents must be a list of objects.")
    clean, seen = [], set()
    for a in agents:
        if not isinstance(a, dict) or not a.get("agent"):
            raise HostError("bad_request",
                            'Each agent needs at least {"agent": "<name>", "state": "..."}.')
        state = a.get("state", "unknown")
        if state not in AGENT_STATES:
            raise HostError("bad_request",
                            f"state must be one of {AGENT_STATES}, got {state!r}.")
        name = str(a["agent"])[:80]
        if name in seen:
            raise HostError("bad_request", f"Agent '{name}' is listed twice in one "
                                           "heartbeat. Report each agent once.")
        seen.add(name)
        mid_turn = a.get("accepts_mid_turn_input")
        if mid_turn is not None and not isinstance(mid_turn, bool):
            raise HostError("bad_request", "accepts_mid_turn_input must be true or false.")
        clean.append((name, str(a.get("harness", ""))[:80], state,
                      str(a.get("detail", ""))[:500], mid_turn))

    with _con() as con:
        row = con.execute("SELECT status FROM hosts WHERE name=?", (host,)).fetchone()
        if row is None:
            # "not registered" is what v0 host agents match on to re-register.
            raise HostError("unknown_host",
                            f"Host '{host}' is not registered. Call host_register first.")
        if row["status"] == "down":
            _alert(con, f"Host '{host}' is back (heartbeat resumed).")
        ts = now()
        con.execute("UPDATE hosts SET last_seen=?, status='up' WHERE name=?", (ts, host))

        before = {r["agent"]: (r["state"], r["since"]) for r in con.execute(
            "SELECT a.agent, a.state, m.since FROM host_agents a LEFT JOIN host_agent_meta m "
            "ON m.host = a.host AND m.agent = a.agent AND m.updated_at = a.updated_at "
            "WHERE a.host=?", (host,))}
        for name, harness, state, _, _ in clean:
            old_state = before.get(name, (None, None))[0]
            if state == "dropped" and old_state != "dropped":
                _alert(con, f"Agent '{name}' ({harness or 'unknown harness'}) on host "
                            f"'{host}' dropped off.")
            if state == "blocked" and old_state != "blocked":
                _alert(con, f"Agent '{name}' on host '{host}' is blocked and may need you.")
        con.execute("DELETE FROM host_agents WHERE host=?", (host,))
        con.executemany("INSERT INTO host_agents VALUES (?,?,?,?,?,?)",
                        [(host, n, h, s, d, ts) for n, h, s, d, _ in clean])

        # since: carried over while the state holds, else now. A missing or
        # stale meta row (no since) restarts the clock at this heartbeat.
        def since(name, state):
            old_state, old_since = before.get(name, (None, None))
            return old_since if old_state == state and old_since else ts
        con.execute("DELETE FROM host_agent_meta WHERE host=?", (host,))
        con.executemany(
            "INSERT INTO host_agent_meta (host, agent, since, accepts_mid_turn_input, "
            "updated_at) VALUES (?,?,?,?,?)",
            [(host, n, since(n, s), None if m is None else int(m), ts)
             for n, _, s, _, m in clean])
    return {"v": v, "ok": True, "next_heartbeat_in_seconds": HEARTBEAT_EVERY}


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
            h["drivers"], h["actions"] = _json_list(h["drivers"]), _json_list(h["actions"])
            h["labels"] = json.loads(h["labels"]) if h["labels"] else {}
            if h["tier_ceiling"] is None:
                h["tier_ceiling"] = DEFAULT_TIER_CEILING
            # Meta counts only when it was written by the same heartbeat as the
            # host_agents row, so anything from before a rollback is ignored.
            h["agents"] = _rows(con.execute(
                "SELECT a.agent, a.harness, a.state, a.detail, a.updated_at, m.since, "
                "m.accepts_mid_turn_input FROM host_agents a LEFT JOIN host_agent_meta m "
                "ON m.host = a.host AND m.agent = a.agent AND m.updated_at = a.updated_at "
                "WHERE a.host=? ORDER BY a.agent",
                (h["name"],)))
            for a in h["agents"]:
                a["source"] = "host"
                if a["accepts_mid_turn_input"] is not None:
                    a["accepts_mid_turn_input"] = bool(a["accepts_mid_turn_input"])
    return hosts


def list_status() -> list[dict]:
    """The unified status view (spec section 4): every agent the hub knows of,
    one row each. source "host" rows come from a host agent's heartbeat; source
    "direct" rows are agents connected to the relay themselves (cloud apps like
    Grok Bot), whose state is known only as standby or unknown."""
    rows = []
    for h in list_hosts():
        for a in h["agents"]:
            rows.append({"agent": a["agent"], "source": "host", "host": h["name"],
                         "host_status": h["status"], "harness": a["harness"],
                         "state": a["state"], "since": a["since"], "detail": a["detail"],
                         "accepts_mid_turn_input": a["accepts_mid_turn_input"],
                         "last_seen": h["last_seen"]})
    for a in list_agents():
        standby = a.get("on_standby_since")
        rows.append({"agent": a["name"], "source": "direct", "host": None,
                     "host_status": None, "harness": a["harness"],
                     "state": "standby" if standby else "unknown", "since": standby,
                     "detail": a["role"] or "", "accepts_mid_turn_input": None,
                     "last_seen": a["last_seen"]})
    return rows


def forget_host(host: str) -> bool:
    """Human only: remove a host from the status view and cut it off. Its host
    invite is revoked, so it can't re-register; to bring the machine back, create
    a new one (relay invite <host> --host). The audit log keeps its history."""
    with _con() as con:
        gone = con.execute("DELETE FROM hosts WHERE name=?", (host,)).rowcount > 0
        con.execute("DELETE FROM host_agents WHERE host=?", (host,))
        con.execute("DELETE FROM host_agent_meta WHERE host=?", (host,))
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
