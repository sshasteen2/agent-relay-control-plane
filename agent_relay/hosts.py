"""Control plane, hub side: hosts, heartbeats, status, drop-off alerts,
commands, escalations, and the audit log.

Speaks protocol v1 (docs/host-agent-protocol.md) and still accepts v0, so host
agents can upgrade one at a time (spec section 8). Each reply mirrors the
request's `v`: a v0 caller gets v0 fields and flat string errors, a v1 caller
gets v1 fields and structured errors. Everything is kept in this module,
separate from the relay core, so it can change without touching the core. The
hub records what host agents report, alerts the human, and queues commands
for hosts to fetch. Issuing requires the commands.issue capability, seeded
on the owner class. Today only the local relay CLI holds an owner credential.

A host agent connects with its own host invite (relay invite <host-name> --host),
calls host_register once, then host_heartbeat every HEARTBEAT_EVERY seconds with the
state of each agent on that machine. A host that misses heartbeats for
RELAY_HOST_STALE_SECONDS is marked down and the human is alerted.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from .core import (
    HUMAN, NAME_RE, RelayError, _capabilities, _class_of, _db, _rows,
    list_agents, now, revoke_invite,
)

PROTOCOL_VERSION = 1           # the newest version this hub speaks
SUPPORTED_VERSIONS = (0, 1)    # v0 stays until no v0 host agents are left (#13)
HEARTBEAT_EVERY = int(os.environ.get("RELAY_HEARTBEAT_SECONDS", "30"))
STALE_SECONDS = int(os.environ.get("RELAY_HOST_STALE_SECONDS", "90"))
ALERT_THREAD = "alerts"
ALERT_SENDER = "relay"

# Agent states a host agent may report (spec section 4).
AGENT_STATES = ("working", "standby", "blocked", "idle", "done", "dropped", "unknown")
# Authority tiers (spec section 5). Tier 4 is labeled human-only because
# agent.answer is never executed autonomously. Issuing any tier requires
# commands.issue.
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
COMMAND_TTL_SECONDS = int(os.environ.get("RELAY_COMMAND_TTL_SECONDS", "3600"))
COMMAND_RESULT_ALERT_SECONDS = int(os.environ.get("RELAY_COMMAND_RESULT_ALERT_SECONDS", "600"))
FETCH_MAX_SECONDS = int(os.environ.get("RELAY_FETCH_MAX_SECONDS", "240"))
FETCH_POLL_INTERVAL = 1.0  # seconds between read-only checks while host_fetch waits
MAX_QUEUED_COMMANDS_PER_HOST = 100
PROMPT_MAX_BYTES = 8192        # 8 KB UTF-8 bytes (spec section 5)
# timeout_s is refused outside this range. The host may clamp a value the
# hub accepted down to its own maximum, which can be lower (spec section 5).
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 1, 3600
# agent and harness are display names, counted in characters like a heartbeat
# and an escalation card, so a name the hub stored can be named in a command.
NAME_MAX_CHARS = 80
START_ARGS_MAX_COUNT = 50
START_ARG_MAX_BYTES = 1024     # agent.start arg values, UTF-8 bytes; refused, not cut
ESCALATION_ID_MAX_CHARS = 128  # spec section 6
ANSWER_TEXT_MAX_CHARS = 2000   # spec section 6
OPTION_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
ESCALATION_TTL_SECONDS = int(os.environ.get("RELAY_ESCALATION_TTL_SECONDS", "3600"))
ESCALATION_TEXT_MAX_CHARS = 2000
ESCALATION_OPTION_LABEL_MAX_CHARS = 80
ESCALATION_MIN_OPTIONS, ESCALATION_MAX_OPTIONS = 1, 8
ESCALATION_KINDS = ("question", "blocked")
GENERIC_BLOCKED_OPTION_ACTIONS = {
    "wake": "agent.wake",
    "prompt": "agent.prompt",
    "interrupt": "agent.interrupt",
}
GENERIC_BLOCKED_OPTIONS = ("wake", "prompt", "interrupt", "ignore")
TIER_CEILING_MIN, TIER_CEILING_MAX = 1, 3
# Spec section 5: closed action table and authority tiers.
COMMAND_ACTIONS = {
    "status.get": 1,
    "agent.wake": 2,
    "agent.prompt": 2,
    "agent.interrupt": 2,
    "agent.start": 3,
    "agent.stop": 3,
    "agent.answer": 4,
}
COMMAND_OUTCOMES = ("applied", "rejected", "expired", "unsupported",
                    "failed", "submitted-unknown")
START_MODES = ("resident", "oneshot")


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
# migration. An identity with commands.issue raises it per host with
# `relay host-ceiling`. It is never derived from the actions a host
# advertises (#13, #21).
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


def _check_v1_only(v, call: str) -> None:
    """Validate protocol version for v1-only calls (host_fetch, host_result,
    host_escalate). v0 callers get unsupported_version in v0's flat error shape
    (spec section 8)."""
    if type(v) is int and v == 0:
        raise HostError("unsupported_version",
                        f"{call} requires protocol v1 (unsupported_version).",
                        versions=[1])
    _check_version(v)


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


def _issuer_class(con, actor: str) -> str:
    """Hub class for a successful commands.issue action.

    The name human stays human. Another owner-class identity is recorded as
    human too: that is the hub's class for an operator (human, agent, host,
    or hub), and the actor column keeps their name. They are not agents.
    """
    if actor == HUMAN or _class_of(con, actor) == "owner":
        return "human"
    klass = _actor_class(con, actor)
    return klass if klass is not None else "agent"


# Passed to audit() when the caller wants the stored class left unset so the
# hub's own classification is used. A caller that passes None stores NULL,
# which is how an unverified actor is recorded (same as the matrix audit).
_ACTOR_CLASS_UNSET = object()


def audit(con, actor: str, action: str, tier: int = 1, target: str = "",
          result: str = "ok", detail: str = "", *,
          actor_class=_ACTOR_CLASS_UNSET) -> None:
    """Record one action. Commands, escalations and ceiling changes go through here.

    actor_class, when passed, is stored as given, including None for a caller
    who could not be identified. Left unset, the hub classifies the actor.
    """
    if tier not in TIERS:
        raise RelayError(f"tier must be one of {sorted(TIERS)}")
    if actor_class is _ACTOR_CLASS_UNSET:
        actor_class = _actor_class(con, actor)
    con.execute("INSERT INTO audit_log (at, actor, actor_class, action, tier, target, "
                "result, detail) VALUES (?,?,?,?,?,?,?,?)",
                (now(), actor, actor_class, action, str(tier), target,
                 result, detail))


def _check_issue(actor: str, action: str, target: str = "") -> None:
    """Gate issuing on the 'commands.issue' capability.

    There is no default actor. An empty actor is refused and audited with no
    class, the way _check_manage records a missing matrix actor. The audit
    commits before the error is raised, so a refusal is not rolled back with
    the command it blocked.
    """
    with _con() as con:
        if actor and "commands.issue" in _capabilities(con, actor):
            return
        verified = bool(actor)
        audit(con, actor or "(unknown)", action, target=target, result="refused",
              detail="missing capability: commands.issue",
              actor_class=_class_of(con, actor) if verified else None)
    who = actor or "(none)"
    raise HostError(
        "unauthorized",
        f"'{who}' doesn't have the 'commands.issue' capability. "
        "Only an identity with 'commands.issue' (owner class; today, the local "
        "relay CLI) can issue host commands.",
        403)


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

def _sweep_host_on_invite_change(con, host: str, reason: str) -> dict:
    """Close queued/delivered commands, close open escalations, and reset the
    host's tier ceiling whenever its invite is revoked, replaced, or forgotten.

    Every closure is audited. Nothing is alerted: the person at the CLI is
    present, and the CLI prints what closed, including the warning that a
    delivered command's action may have run.
    """
    ts = now()
    rejected, failed = [], []
    for r in con.execute(
        "SELECT id, action, tier, agent FROM host_commands "
        "WHERE host=? AND state='queued' ORDER BY rowid", (host,)
    ).fetchall():
        con.execute(
            "UPDATE host_commands SET state='closed', completed_at=?, "
            "outcome='rejected', reason=? WHERE id=? AND state='queued'",
            (ts, reason, r["id"]))
        target = f"{host}/{r['agent']}" if r["agent"] else host
        audit(con, "hub", "command_rejected", tier=r["tier"], target=target,
              result="rejected",
              detail=f"id={r['id']} action={r['action']} reason={reason}")
        rejected.append({"id": r["id"], "action": r["action"], "agent": r["agent"],
                         "host": host, "reason": reason})

    label = reason.replace("_", " ")
    for r in con.execute(
        "SELECT id, action, tier, agent FROM host_commands "
        "WHERE host=? AND state='delivered' ORDER BY rowid", (host,)
    ).fetchall():
        detail_msg = f"{label} before a result; the action may have run"
        con.execute(
            "UPDATE host_commands SET state='closed', completed_at=?, "
            "outcome='failed', reason=?, detail=? WHERE id=? AND state='delivered'",
            (ts, reason, detail_msg, r["id"]))
        target = f"{host}/{r['agent']}" if r["agent"] else host
        audit(con, "hub", "command_failed", tier=r["tier"], target=target,
              result="failed",
              detail=f"id={r['id']} action={r['action']} {detail_msg}")
        failed.append({"id": r["id"], "action": r["action"], "agent": r["agent"],
                       "host": host, "reason": reason, "detail": detail_msg})

    for r in con.execute(
        "SELECT escalation_id, agent FROM host_escalations "
        "WHERE host=? AND closed_at IS NULL ORDER BY rowid", (host,)
    ).fetchall():
        con.execute(
            "UPDATE host_escalations SET closed_at=?, close_reason=? "
            "WHERE host=? AND escalation_id=? AND closed_at IS NULL",
            (ts, reason, host, r["escalation_id"]))
        audit(con, "hub", "escalation_closed", tier=1,
              target=f"{host}/{r['agent']}", result="closed",
              detail=f"escalation_id={r['escalation_id']} reason={reason}")

    if con.execute(
        "UPDATE hosts SET tier_ceiling=NULL WHERE name=? AND tier_ceiling IS NOT NULL",
        (host,)
    ).rowcount:
        audit(con, "hub", "host_ceiling_reset", tier=DEFAULT_TIER_CEILING, target=host,
              detail=f"reset to {DEFAULT_TIER_CEILING} ({reason})")
    return {"rejected": rejected, "failed": failed}


def mark_host_invite(host: str) -> dict:
    with _con() as con:
        closed = _sweep_host_on_invite_change(con, host, "invite_replaced")
        con.execute("INSERT OR REPLACE INTO host_invites VALUES (?,?)", (host, now()))
        audit(con, "human", "host_invite", target=host)
    return closed


def unmark_host_invite(host: str, *, reason: str = "invite_revoked") -> dict:
    with _con() as con:
        closed = _sweep_host_on_invite_change(con, host, reason)
        if con.execute("DELETE FROM host_invites WHERE name=?", (host,)).rowcount:
            audit(con, "human", "host_invite_removed", target=host)
    return closed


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
        reply["fetch_max_seconds"] = FETCH_MAX_SECONDS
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

        inv = con.execute("SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
        current_hash = inv["token_hash"] if inv else None

        before = {r["agent"]: (r["state"], r["since"]) for r in con.execute(
            "SELECT a.agent, a.state, m.since FROM host_agents a LEFT JOIN host_agent_meta m "
            "ON m.host = a.host AND m.agent = a.agent AND m.updated_at = a.updated_at "
            "WHERE a.host=?", (host,))}
        for name, harness, state, _, _ in clean:
            old_state = before.get(name, (None, None))[0]
            if state != "blocked":
                for er in con.execute(
                    "SELECT escalation_id FROM host_escalations "
                    "WHERE host=? AND agent=? AND closed_at IS NULL",
                    (host, name)).fetchall():
                    con.execute(
                        "UPDATE host_escalations SET closed_at=?, close_reason='agent_unblocked' "
                        "WHERE host=? AND escalation_id=? AND closed_at IS NULL",
                        (ts, host, er["escalation_id"]))
                    audit(con, host, "escalation_closed", tier=1,
                          target=f"{host}/{name}", result="closed",
                          detail=f"escalation_id={er['escalation_id']} "
                                 f"reason=agent_unblocked state={state}")
            if state == "dropped" and old_state != "dropped":
                _alert(con, f"Agent '{name}' ({harness or 'unknown harness'}) on host "
                            f"'{host}' dropped off.")
            if state == "blocked" and old_state != "blocked":
                if not _has_open_escalation(con, host, name, current_hash):
                    _alert(con, f"Agent '{name}' on host '{host}' is blocked and may need you.")
        for name in before:
            if name not in seen:
                for er in con.execute(
                    "SELECT escalation_id FROM host_escalations "
                    "WHERE host=? AND agent=? AND closed_at IS NULL",
                    (host, name)).fetchall():
                    con.execute(
                        "UPDATE host_escalations SET closed_at=?, close_reason='agent_gone' "
                        "WHERE host=? AND escalation_id=? AND closed_at IS NULL",
                        (ts, host, er["escalation_id"]))
                    audit(con, host, "escalation_closed", tier=1,
                          target=f"{host}/{name}", result="closed",
                          detail=f"escalation_id={er['escalation_id']} "
                                 "reason=agent_gone")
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
            h["queued_commands"] = con.execute(
                "SELECT COUNT(*) FROM host_commands WHERE host=? AND state='queued'",
                (h["name"],)).fetchone()[0]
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


# ---------------------------------------------------------------- commands
# Command queue (spec sections 5, 7, 9). Issuing requires commands.issue.
# None of these functions are exposed over REST or MCP: the relay CLI calls them.

def _new_command_id() -> str:
    return f"cmd_{secrets.token_hex(12)}"


def _cmd_row(row) -> dict:
    d = dict(row)
    d["args"] = json.loads(d["args"]) if d.get("args") else {}
    return d


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _bounded(value: str, field: str, limit: int) -> str:
    """Refuse a string over `limit` UTF-8 bytes. Never truncate: a shortened
    argument would not be the one the issuer wrote."""
    size = _utf8_len(value)
    if size > limit:
        raise HostError("bad_request",
                        f"{field} may be at most {limit} bytes of UTF-8 ({size} given).")
    return value


def _chars(value: str, field: str, limit: int) -> str:
    """Refuse a name over `limit` characters. Never truncate: a shortened
    name would point at a different agent."""
    n = len(value)
    if n > limit:
        raise HostError("bad_request",
                        f"{field} may be at most {limit} characters ({n} given).")
    return value


def _whole_timeout(value) -> int:
    """timeout_s is a whole number of seconds, so a host can decode it as an int."""
    if isinstance(value, bool):
        number = None
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        number = None
    if number is None or not (TIMEOUT_MIN_S <= number <= TIMEOUT_MAX_S):
        raise HostError(
            "bad_request",
            f"timeout_s must be a whole number of seconds from {TIMEOUT_MIN_S} "
            f"to {TIMEOUT_MAX_S}.")
    return number


def _validate_command_args(action: str, args: dict | None) -> tuple[dict, str | None, str | None]:
    """Validate action and args against spec section 5. Returns (clean_args, agent, escalation_id)."""
    if action not in COMMAND_ACTIONS:
        raise HostError("bad_request",
                        f"Unknown action {action!r}; valid actions: {', '.join(COMMAND_ACTIONS)}.")
    if args is None:
        raw = {}
    elif not isinstance(args, dict):
        raise HostError("bad_request", "args must be an object.")
    else:
        raw = dict(args)

    def check_keys(allowed: set[str]) -> None:
        extra = sorted(set(raw) - allowed)
        if extra:
            raise HostError("bad_request",
                            f"Unexpected argument(s) for '{action}': {', '.join(extra)}.")

    def req_str(key: str) -> str:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise HostError("bad_request", f"'{action}' requires a non-empty string '{key}'.")
        return val

    def req_name(key: str) -> str:
        return _chars(req_str(key), key, NAME_MAX_CHARS)

    if action == "status.get":
        check_keys(set())
        return {}, None, None

    if action in ("agent.wake", "agent.interrupt", "agent.stop"):
        check_keys({"agent"})
        ag = req_name("agent")
        return {"agent": ag}, ag, None

    if action == "agent.prompt":
        check_keys({"agent", "text", "timeout_s"})
        ag = req_name("agent")
        text = raw.get("text")
        if not isinstance(text, str) or len(text) == 0:
            raise HostError("bad_request", "'agent.prompt' requires a non-empty string 'text'.")
        if len(text.encode("utf-8")) > PROMPT_MAX_BYTES:
            raise HostError("bad_request",
                            f"agent.prompt text may be at most {PROMPT_MAX_BYTES} UTF-8 bytes.")
        clean: dict = {"agent": ag, "text": text}
        if "timeout_s" in raw and raw["timeout_s"] is not None:
            clean["timeout_s"] = _whole_timeout(raw["timeout_s"])
        return clean, ag, None

    if action == "agent.start":
        check_keys({"agent", "harness", "mode", "cwd", "args"})
        ag = req_name("agent")
        harness = req_name("harness")
        mode = raw.get("mode")
        if not isinstance(mode, str) or mode not in START_MODES:
            raise HostError("bad_request",
                            f"'agent.start' requires mode in {START_MODES}, got {mode!r}.")
        clean = {"agent": ag, "harness": harness, "mode": mode}
        if "cwd" in raw and raw["cwd"] is not None:
            cwd = raw["cwd"]
            if not isinstance(cwd, str) or not cwd.strip():
                raise HostError("bad_request", "cwd must be a non-empty string.")
            clean["cwd"] = cwd
        if "args" in raw and raw["args"] is not None:
            a_list = raw["args"]
            if not isinstance(a_list, list) or not all(isinstance(x, str) for x in a_list):
                raise HostError("bad_request", "args must be a list of strings.")
            if len(a_list) > START_ARGS_MAX_COUNT:
                raise HostError(
                    "bad_request",
                    f"agent.start args may list at most {START_ARGS_MAX_COUNT} values "
                    f"({len(a_list)} given).")
            for i, item in enumerate(a_list):
                _bounded(item, f"args[{i}]", START_ARG_MAX_BYTES)
            clean["args"] = list(a_list)
        return clean, ag, None

    # action == "agent.answer"
    check_keys({"escalation_id", "option", "text"})
    esc_id = req_str("escalation_id")
    if len(esc_id) > ESCALATION_ID_MAX_CHARS:
        raise HostError("bad_request",
                        f"escalation_id may be at most {ESCALATION_ID_MAX_CHARS} characters.")
    clean = {"escalation_id": esc_id}
    opt = raw.get("option")
    text = raw.get("text")
    if opt is not None and text is not None:
        raise HostError("bad_request", "Pass either an option or --text.")
    if opt is not None:
        if not isinstance(opt, str) or not OPTION_ID_RE.match(opt):
            raise HostError("bad_request",
                            "option must be 1-64 characters matching [a-z0-9_-].")
        clean["option"] = opt
    if text is not None:
        if not isinstance(text, str) or len(text) == 0:
            raise HostError("bad_request", "text must be a non-empty string.")
        if len(text) > ANSWER_TEXT_MAX_CHARS:
            raise HostError("bad_request",
                            f"agent.answer text may be at most {ANSWER_TEXT_MAX_CHARS} characters.")
        clean["text"] = text
    if "option" not in clean and "text" not in clean:
        raise HostError("bad_request", "'agent.answer' requires 'option' or 'text'.")
    return clean, None, esc_id


def queue_command(
    host: str,
    action: str,
    args: dict | None = None,
    *,
    issued_by: str,
    expires_in: int | float | None = None,
    expires_at: str | None = None,
    escalation_id: str | None = None,
    agent: str | None = None,
) -> dict:
    """Validate and enqueue a command for a registered host.

    issued_by is required and has no default: the caller passes the actor.
    The actor needs the 'commands.issue' capability (seeded on the owner class).
    """
    _check_issue(issued_by, "command_queued", host)
    clean_args, arg_agent, arg_esc_id = _validate_command_args(action, args)
    tier = COMMAND_ACTIONS[action]
    target_agent = arg_agent if arg_agent is not None else agent
    if isinstance(target_agent, str) and arg_agent is None:
        target_agent = _chars(target_agent, "agent", NAME_MAX_CHARS)
    esc_id = arg_esc_id if arg_esc_id is not None else escalation_id

    if expires_in is not None and expires_at is not None:
        raise HostError("bad_request", "Pass either expires_in or expires_at, not both.")
    issued_dt = datetime.now(timezone.utc).replace(microsecond=0)
    issued_at = issued_dt.isoformat(timespec="seconds")
    max_exp_dt = issued_dt + timedelta(seconds=COMMAND_TTL_SECONDS)
    if expires_in is not None:
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
            raise HostError("bad_request", "expires_in must be a positive number of seconds.")
        exp_dt = min(issued_dt + timedelta(seconds=expires_in), max_exp_dt)
    elif expires_at is not None:
        try:
            req_dt = datetime.fromisoformat(expires_at)
        except (TypeError, ValueError):
            raise HostError("bad_request", f"Invalid expires_at timestamp: {expires_at!r}.")
        if req_dt.tzinfo is None:
            raise HostError("bad_request", "expires_at must include a timezone offset.")
        req_dt = req_dt.astimezone(timezone.utc).replace(microsecond=0)
        if req_dt <= issued_dt:
            raise HostError("bad_request", "expires_at must be in the future.")
        exp_dt = min(req_dt, max_exp_dt)
    else:
        exp_dt = max_exp_dt
    exp_str = exp_dt.isoformat(timespec="seconds")

    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        return _enqueue_command_in_tx(
            con, host, action, clean_args, tier=tier, target_agent=target_agent,
            esc_id=esc_id, issued_by=issued_by, issued_at=issued_at, exp_str=exp_str)


def _compute_command_expiry(expires_in: int | float | None = None,
                            expires_at: str | None = None) -> tuple[str, str]:
    """Compute (issued_at, expires_at) UTC ISO-8601 strings, capped by COMMAND_TTL_SECONDS."""
    if expires_in is not None and expires_at is not None:
        raise HostError("bad_request", "Pass either expires_in or expires_at, not both.")
    issued_dt = datetime.now(timezone.utc).replace(microsecond=0)
    issued_at = issued_dt.isoformat(timespec="seconds")
    max_exp_dt = issued_dt + timedelta(seconds=COMMAND_TTL_SECONDS)
    if expires_in is not None:
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
            raise HostError("bad_request", "expires_in must be a positive number of seconds.")
        exp_dt = min(issued_dt + timedelta(seconds=expires_in), max_exp_dt)
    elif expires_at is not None:
        try:
            req_dt = datetime.fromisoformat(expires_at)
        except (TypeError, ValueError):
            raise HostError("bad_request", f"Invalid expires_at timestamp: {expires_at!r}.")
        if req_dt.tzinfo is None:
            raise HostError("bad_request", "expires_at must include a timezone offset.")
        req_dt = req_dt.astimezone(timezone.utc).replace(microsecond=0)
        if req_dt <= issued_dt:
            raise HostError("bad_request", "expires_at must be in the future.")
        exp_dt = min(req_dt, max_exp_dt)
    else:
        exp_dt = max_exp_dt
    return issued_at, exp_dt.isoformat(timespec="seconds")


def _enqueue_command_in_tx(
    con,
    host: str,
    action: str,
    clean_args: dict,
    *,
    tier: int,
    target_agent: str | None,
    esc_id: str | None,
    issued_by: str,
    issued_at: str,
    exp_str: str,
) -> dict:
    """Validate host state, ceiling, advertised actions, and queue cap inside an
    open BEGIN IMMEDIATE transaction, insert the command, and audit it."""
    cmd_id = _new_command_id()
    host_row = con.execute(
        "SELECT name, actions, tier_ceiling, last_fetch_at FROM hosts WHERE name=?",
        (host,)).fetchone()
    if host_row is None:
        raise HostError("unknown_host", f"Host '{host}' is not registered.")
    is_host = con.execute(
        "SELECT 1 FROM host_invites WHERE name=?", (host,)).fetchone()
    inv = con.execute(
        "SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
    if not is_host or inv is None:
        raise HostError("unauthorized",
                        f"Host '{host}' has no active host invite.", 403)
    invite_hash = inv["token_hash"]

    advertised = _json_list(host_row["actions"]) or []
    if action not in advertised:
        raise HostError("unsupported_action",
                        f"Host '{host}' does not advertise action '{action}'.")

    ceiling = (host_row["tier_ceiling"] if host_row["tier_ceiling"] is not None
               else DEFAULT_TIER_CEILING)
    if tier != 4 and tier > ceiling:
        raise HostError(
            "unauthorized",
            f"Action '{action}' requires tier {tier}, but host '{host}' has tier "
            f"ceiling {ceiling}. Raise it with: relay host-ceiling {host} {tier}",
            403)

    queued_count = con.execute(
        "SELECT COUNT(*) FROM host_commands WHERE host=? AND state='queued'",
        (host,)).fetchone()[0]
    if queued_count >= MAX_QUEUED_COMMANDS_PER_HOST:
        raise HostError(
            "rate_limited",
            f"Host '{host}' already has {MAX_QUEUED_COMMANDS_PER_HOST} queued commands "
            f"(the per-host limit); wait for delivery or cancel queued commands.",
            429)

    con.execute(
        """INSERT INTO host_commands (
               id, host, invite_hash, agent, action, tier, args,
               issued_by, issued_at, expires_at, state, escalation_id)
           VALUES (?,?,?,?,?,?,?,?,?,?, 'queued', ?)""",
        (cmd_id, host, invite_hash, target_agent, action, tier,
         json.dumps(clean_args), issued_by, issued_at, exp_str, esc_id))
    target = f"{host}/{target_agent}" if target_agent else host
    audit(con, issued_by, "command_queued", tier=tier, target=target,
          result="queued",
          detail=f"id={cmd_id} action={action} expires_at={exp_str}",
          actor_class=_issuer_class(con, issued_by))
    row = con.execute("SELECT * FROM host_commands WHERE id=?", (cmd_id,)).fetchone()
    return _cmd_row(row)


def set_tier_ceiling(host: str, ceiling: int, *, actor: str) -> dict:
    """Set a host's tier_ceiling (1-3). Requires 'commands.issue'; no default actor.

    Lowering it rejects queued commands above the new ceiling (except tier 4).
    Each closure is audited and returned for the CLI to print. No alert.
    """
    _check_issue(actor, "host_ceiling", host)
    if type(ceiling) is not int or not (TIER_CEILING_MIN <= ceiling <= TIER_CEILING_MAX):
        raise HostError(
            "bad_request",
            f"tier_ceiling must be an integer between {TIER_CEILING_MIN} and {TIER_CEILING_MAX}.")
    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT tier_ceiling FROM hosts WHERE name=?", (host,)).fetchone()
        if row is None:
            raise HostError("unknown_host", f"Host '{host}' is not registered.")
        old_ceiling = (row["tier_ceiling"] if row["tier_ceiling"] is not None
                       else DEFAULT_TIER_CEILING)
        con.execute("UPDATE hosts SET tier_ceiling=? WHERE name=?", (ceiling, host))
        audit(con, actor, "host_ceiling", tier=ceiling, target=host,
              detail=f"{old_ceiling} -> {ceiling}",
              actor_class=_issuer_class(con, actor))

        ts = now()
        rejected_ids = []
        for r in con.execute(
            "SELECT id, action, tier, agent FROM host_commands "
            "WHERE host=? AND state='queued' AND tier > ? AND tier != 4 ORDER BY rowid",
            (host, ceiling)
        ).fetchall():
            con.execute(
                "UPDATE host_commands SET state='closed', completed_at=?, "
                "outcome='rejected', reason='ceiling_lowered' "
                "WHERE id=? AND state='queued'",
                (ts, r["id"]))
            target = f"{host}/{r['agent']}" if r["agent"] else host
            audit(con, "hub", "command_rejected", tier=r["tier"], target=target,
                  result="rejected",
                  detail=f"id={r['id']} action={r['action']} reason=ceiling_lowered")
            rejected_ids.append(r["id"])
    return {"host": host, "old_ceiling": old_ceiling, "tier_ceiling": ceiling,
            "rejected_commands": rejected_ids}


def cancel_command(cmd_id: str, *, actor: str) -> dict:
    """Cancel a queued command. Requires 'commands.issue'; no default actor.

    Delivered or closed commands cannot be cancelled. The CLI prints the
    closed command; this sends no alert.
    """
    _check_issue(actor, "command_cancelled", cmd_id)
    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM host_commands WHERE id=?", (cmd_id,)).fetchone()
        if row is None:
            raise HostError("bad_request", f"Unknown command '{cmd_id}'.")
        if row["state"] != "queued":
            raise HostError(
                "bad_request",
                f"Command '{cmd_id}' cannot be cancelled (state is '{row['state']}'). "
                "Only queued commands can be cancelled.")
        ts = now()
        con.execute(
            "UPDATE host_commands SET state='closed', completed_at=?, "
            "outcome='rejected', reason='cancelled' WHERE id=? AND state='queued'",
            (ts, cmd_id))
        target = f"{row['host']}/{row['agent']}" if row["agent"] else row["host"]
        audit(con, actor, "command_cancelled", tier=row["tier"], target=target,
              result="rejected",
              detail=f"id={cmd_id} action={row['action']} reason=cancelled",
              actor_class=_issuer_class(con, actor))
        updated = con.execute("SELECT * FROM host_commands WHERE id=?", (cmd_id,)).fetchone()
    return _cmd_row(updated)


def get_command(cmd_id: str) -> dict | None:
    """Return one command by id, or None if not found."""
    with _con() as con:
        row = con.execute("SELECT * FROM host_commands WHERE id=?", (cmd_id,)).fetchone()
    return _cmd_row(row) if row else None


def list_commands(host: str | None = None, *, open_only: bool = False,
                  limit: int = 50) -> list[dict]:
    """List commands in issue order (most recent rows up to limit)."""
    clauses, params = [], []
    if host is not None:
        clauses.append("host=?")
        params.append(host)
    if open_only:
        clauses.append("state IN ('queued', 'delivered')")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 1000)))
    with _con() as con:
        rows = con.execute(
            f"SELECT * FROM host_commands {where} ORDER BY rowid DESC LIMIT ?",
            params).fetchall()
    return [_cmd_row(r) for r in reversed(rows)]


def _orphan_command_reason(con, host: str, stored_hash: str,
                           seen: dict[str, tuple[bool, str | None]]) -> str | None:
    """Why a command no longer belongs to a live host, or None if it does.

    Schema-2 forget_host deletes the hosts row and the host_invites marker, and
    revokes the invite only when that marker was still there, so a forgotten
    host can leave a matching invite behind. A missing hosts row is therefore
    host_forgotten even when the hash still matches. A hosts row with no invite
    is invite_revoked; a hosts row whose hash differs is invite_replaced. Those
    are the reasons _sweep_host_on_invite_change records. Both close quietly
    (audit, no alert): the CLI prints a sweep the person just did, and a
    schema-2 hub could not have alerted for a command it left behind.
    """
    if host not in seen:
        present = con.execute(
            "SELECT 1 FROM hosts WHERE name=?", (host,)).fetchone() is not None
        inv = con.execute(
            "SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
        seen[host] = (present, None if inv is None else inv["token_hash"])
    present, token_hash = seen[host]
    if not present:
        return "host_forgotten"
    if token_hash is None:
        return "invite_revoked"
    if token_hash != stored_hash:
        return "invite_replaced"
    return None


def _close_orphaned_command(con, row, reason: str, ts: str, *, delivered: bool) -> None:
    """Close one command a missing host or invite left behind. No alert."""
    target = f"{row['host']}/{row['agent']}" if row["agent"] else row["host"]
    if delivered:
        detail_msg = f"{reason.replace('_', ' ')} before a result; the action may have run"
        if con.execute(
            "UPDATE host_commands SET state='closed', completed_at=?, "
            "outcome='failed', reason=?, detail=? "
            "WHERE id=? AND state='delivered' AND overdue_alerted_at IS NULL",
            (ts, reason, detail_msg, row["id"])
        ).rowcount:
            audit(con, "hub", "command_failed", tier=row["tier"], target=target,
                  result="failed",
                  detail=f"id={row['id']} action={row['action']} {detail_msg}")
        return
    if con.execute(
        "UPDATE host_commands SET state='closed', completed_at=?, "
        "outcome='rejected', reason=? WHERE id=? AND state='queued'",
        (ts, reason, row["id"])
    ).rowcount:
        audit(con, "hub", "command_rejected", tier=row["tier"], target=target,
              result="rejected",
              detail=f"id={row['id']} action={row['action']} reason={reason}")


def expire_commands(now_ts: str | None = None) -> list[str]:
    """Close queued commands whose expires_at has passed.

    Audits every real expiry and sends one summary alert for the sweep.
    A command with no hosts row, no invite, or a different invite hash is
    closed with the same reason and audit event as the invite sweep, and
    without an alert. Does zero writes when nothing is due. Called by the
    watchdog and CLI.
    """
    ts = now_ts or now()
    with _con() as con:
        due = con.execute(
            "SELECT id, host, invite_hash, agent, action, tier, expires_at "
            "FROM host_commands "
            "WHERE state='queued' AND expires_at <= ? ORDER BY rowid",
            (ts,)).fetchall()
        if not due:
            return []
        expired = []
        seen: dict[str, tuple[bool, str | None]] = {}
        con.execute("BEGIN IMMEDIATE")
        for r in due:
            reason = _orphan_command_reason(con, r["host"], r["invite_hash"], seen)
            if reason:
                _close_orphaned_command(con, r, reason, ts, delivered=False)
                continue
            if con.execute(
                "UPDATE host_commands SET state='closed', completed_at=?, "
                "outcome='expired', reason='ttl_expired' "
                "WHERE id=? AND state='queued'",
                (ts, r["id"])
            ).rowcount:
                target = f"{r['host']}/{r['agent']}" if r["agent"] else r["host"]
                audit(con, "hub", "command_expired", tier=r["tier"], target=target,
                      result="expired",
                      detail=f"id={r['id']} action={r['action']} expires_at={r['expires_at']}")
                expired.append(r)
        if expired:
            parts = ", ".join(
                f"{r['id']} ({r['action']} on '{r['host']}')" for r in expired)
            noun = "command" if len(expired) == 1 else "commands"
            _alert(con, f"{len(expired)} queued {noun} expired before delivery: {parts}.")
    return [r["id"] for r in expired]


def _invite_hash(host: str) -> str | None:
    with _con() as con:
        row = con.execute("SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
    return row["token_hash"] if row else None


def _claim_commands(host: str, *, touch_fetch: bool,
                    expect_hash: str | None = None) -> list[dict]:
    """Atomically check and claim all eligible queued commands for host.
    Re-checks expiry, invite_hash, tier_ceiling, and advertised actions inside
    BEGIN IMMEDIATE. Eligible commands move to 'delivered' (at-most-once) and
    are returned as spec section 5 envelopes in issue order. One summary alert
    for the commands this batch closes is written in that same transaction."""
    ts = now()
    envelopes: list[dict] = []
    closed: list[str] = []
    seen_invites: dict[str, tuple[bool, str | None]] = {}
    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        host_row = con.execute(
            "SELECT actions, tier_ceiling FROM hosts WHERE name=?", (host,)
        ).fetchone()
        if host_row is None:
            raise HostError("unknown_host",
                            f"Host '{host}' is not registered. Call host_register first.")
        is_host = con.execute(
            "SELECT 1 FROM host_invites WHERE name=?", (host,)
        ).fetchone()
        if not is_host:
            raise HostError("unauthorized",
                            f"'{host}' has an agent invite, not a host invite. The human "
                            f"creates host invites with: relay invite {host} --host", 403)
        inv = con.execute(
            "SELECT token_hash FROM invites WHERE agent=?", (host,)
        ).fetchone()
        if inv is None:
            raise HostError("unauthorized",
                            f"Host '{host}' has no active host invite.", 401)
        invite_hash = inv["token_hash"]
        if expect_hash is not None and invite_hash != expect_hash:
            # The host was re-invited while this fetch waited: the caller holds
            # the old secret, so it must not receive the new invite's commands.
            raise HostError("unauthorized",
                            f"Host '{host}' was re-invited; this secret is no longer valid.",
                            401)

        if touch_fetch:
            con.execute("UPDATE hosts SET last_fetch_at=? WHERE name=?", (ts, host))

        advertised = _json_list(host_row["actions"]) or []
        ceiling = (host_row["tier_ceiling"] if host_row["tier_ceiling"] is not None
                   else DEFAULT_TIER_CEILING)

        rows = con.execute(
            "SELECT * FROM host_commands WHERE host=? AND state='queued' ORDER BY rowid",
            (host,)).fetchall()
        for r in rows:
            target = f"{host}/{r['agent']}" if r["agent"] else host
            if r["expires_at"] <= ts:
                con.execute(
                    "UPDATE host_commands SET state='closed', completed_at=?, "
                    "outcome='expired', reason='ttl_expired' "
                    "WHERE id=? AND state='queued'",
                    (ts, r["id"]))
                audit(con, "hub", "command_expired", tier=r["tier"], target=target,
                      result="expired",
                      detail=f"id={r['id']} action={r['action']} expires_at={r['expires_at']}")
                closed.append(f"{r['id']} ({r['action']}) expired")
                continue
            if r["invite_hash"] != invite_hash:
                # The host row and the invite were both read above, so a stored
                # hash that no longer matches is the invite_replaced reason
                # _orphan_command_reason already computes.
                reason = _orphan_command_reason(
                    con, host, r["invite_hash"], seen_invites) or "invite_replaced"
                con.execute(
                    "UPDATE host_commands SET state='closed', completed_at=?, "
                    "outcome='rejected', reason=? "
                    "WHERE id=? AND state='queued'",
                    (ts, reason, r["id"]))
                audit(con, "hub", "command_rejected", tier=r["tier"], target=target,
                      result="rejected",
                      detail=f"id={r['id']} action={r['action']} reason={reason}")
                closed.append(f"{r['id']} ({r['action']}) rejected: {reason}")
                continue
            if r["tier"] != 4 and r["tier"] > ceiling:
                con.execute(
                    "UPDATE host_commands SET state='closed', completed_at=?, "
                    "outcome='rejected', reason='ceiling_lowered' "
                    "WHERE id=? AND state='queued'",
                    (ts, r["id"]))
                audit(con, "hub", "command_rejected", tier=r["tier"], target=target,
                      result="rejected",
                      detail=f"id={r['id']} action={r['action']} reason=ceiling_lowered")
                closed.append(f"{r['id']} ({r['action']}) rejected: tier ceiling is {ceiling}")
                continue
            if r["action"] not in advertised:
                con.execute(
                    "UPDATE host_commands SET state='closed', completed_at=?, "
                    "outcome='unsupported', reason='unsupported_action' "
                    "WHERE id=? AND state='queued'",
                    (ts, r["id"]))
                audit(con, "hub", "command_unsupported", tier=r["tier"], target=target,
                      result="unsupported",
                      detail=f"id={r['id']} action={r['action']} reason=unsupported_action")
                closed.append(f"{r['id']} ({r['action']}) unsupported")
                continue

            if con.execute(
                "UPDATE host_commands SET state='delivered', delivered_at=? "
                "WHERE id=? AND state='queued'",
                (ts, r["id"])
            ).rowcount:
                audit(con, host, "command_delivered", tier=r["tier"], target=target,
                      result="delivered",
                      detail=f"id={r['id']} action={r['action']}")
                envelopes.append({
                    "v": 1,
                    "id": r["id"],
                    "action": r["action"],
                    "args": json.loads(r["args"]) if r["args"] else {},
                    "tier": r["tier"],
                    "issued_by": r["issued_by"],
                    "ts": r["issued_at"],
                    "expires_at": r["expires_at"],
                })
        if closed:
            noun = "command" if len(closed) == 1 else "commands"
            _alert(con, f"Closed {len(closed)} queued {noun} at fetch for '{host}': "
                        + "; ".join(closed) + ".")
    return envelopes


def _has_queued_or_invalid(host: str, expect_hash: str | None = None) -> bool:
    """Read-only poll check: True if host has a queued command or its invite/
    registration changed while waiting (so the fetch loop should wake up).

    Uses core._db() rather than _con(). host_fetch has already migrated through
    _con() before it waits, and these reads only touch tables that migration
    has committed (host_commands, host_invites, invites, hosts). Skipping the
    hosts schema script and the version read does not change the answer: the
    check never writes, row access still works, and a missing table would
    raise instead of looking like an empty queue.
    """
    with _db() as con:
        if con.execute(
            "SELECT 1 FROM host_commands WHERE host=? AND state='queued' LIMIT 1",
            (host,)).fetchone():
            return True
        if not con.execute("SELECT 1 FROM host_invites WHERE name=?", (host,)).fetchone():
            return True
        inv = con.execute("SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
        if inv is None or (expect_hash is not None and inv["token_hash"] != expect_hash):
            return True
        if not con.execute("SELECT 1 FROM hosts WHERE name=?", (host,)).fetchone():
            return True
    return False


async def host_fetch(host: str, wait_seconds: int | float | None = None,
                     v: int = 0) -> dict:
    """Host agent call (v1 only): long-poll for queued commands for this host.

    When wait_seconds is omitted, long-polls up to RELAY_FETCH_MAX_SECONDS
    (default 240); 0 or a negative value polls once and returns immediately.
    Positive values are capped at RELAY_FETCH_MAX_SECONDS. Commands are claimed
    at most once inside BEGIN IMMEDIATE; no write lock is held while waiting.
    """
    if not is_host_invite(host):
        raise HostError("unauthorized",
                        f"'{host}' has an agent invite, not a host invite. The human "
                        f"creates host invites with: relay invite {host} --host", 403)
    _check_v1_only(v, "host_fetch")
    if wait_seconds is None:
        wait = float(max(0, FETCH_MAX_SECONDS))
    else:
        if (isinstance(wait_seconds, bool)
                or not isinstance(wait_seconds, (int, float))
                or not math.isfinite(wait_seconds)):
            raise HostError("bad_request",
                            "wait_seconds must be a finite number.")
        wait = 0.0 if wait_seconds <= 0 else min(float(wait_seconds), float(FETCH_MAX_SECONDS))

    start_hash = _invite_hash(host)
    cmds = _claim_commands(host, touch_fetch=True, expect_hash=start_hash)
    if cmds or wait <= 0:
        return {"v": 1, "commands": cmds}

    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return {"v": 1, "commands": []}
        await asyncio.sleep(min(FETCH_POLL_INTERVAL, remaining))
        if _has_queued_or_invalid(host, start_hash):
            cmds = _claim_commands(host, touch_fetch=False, expect_hash=start_hash)
            if cmds:
                return {"v": 1, "commands": cmds}


def host_result(host: str, id: str = "", outcome: str = "", reason: str = "",
                detail: str = "", v: int = 0) -> dict:
    """Host agent call (v1 only): report the outcome of a delivered command.

    Idempotent: re-sending a result for an already-closed delivered command
    changes nothing and echoes the stored outcome (spec section 7).
    """
    if not is_host_invite(host):
        raise HostError("unauthorized",
                        f"'{host}' has an agent invite, not a host invite. The human "
                        f"creates host invites with: relay invite {host} --host", 403)
    _check_v1_only(v, "host_result")
    if not isinstance(id, str) or not id.strip():
        raise HostError("bad_request", "host_result requires a non-empty string 'id'.")
    if not isinstance(outcome, str) or outcome not in COMMAND_OUTCOMES:
        raise HostError("bad_request",
                        f"outcome must be one of {COMMAND_OUTCOMES}, got {outcome!r}.")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise HostError("bad_request", "reason must be a string.")
    if detail is None:
        detail = ""
    if not isinstance(detail, str):
        raise HostError("bad_request", "detail must be a string.")

    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM host_commands WHERE id=?", (id,)).fetchone()
        if row is None or row["host"] != host:
            raise HostError("bad_request", f"Unknown command '{id}'.")
        if row["state"] == "queued":
            raise HostError("bad_request",
                            f"Command '{id}' has not been delivered yet.")
        if row["state"] == "closed":
            if row["delivered_at"] is None:
                raise HostError("bad_request",
                                f"Command '{id}' was never delivered.")
            return {"v": 1, "ok": True, "id": id, "outcome": row["outcome"]}

        ts = now()
        clean_reason = reason[:200] or None
        clean_detail = detail[:2000] or None
        con.execute(
            "UPDATE host_commands SET state='closed', completed_at=?, "
            "outcome=?, reason=?, detail=? WHERE id=? AND state='delivered'",
            (ts, outcome, clean_reason, clean_detail, id))
        target = f"{host}/{row['agent']}" if row["agent"] else host
        parts = [f"id={id}", f"action={row['action']}"]
        if clean_reason:
            parts.append(f"reason={clean_reason}")
        if clean_detail:
            parts.append(f"detail={clean_detail[:200]}")
        audit(con, host, "command_result", tier=row["tier"], target=target,
              result=outcome, detail=" ".join(parts))
        if outcome == "applied" and row["escalation_id"]:
            esc_row = con.execute(
                "SELECT agent, closed_at FROM host_escalations "
                "WHERE host=? AND escalation_id=?",
                (host, row["escalation_id"])).fetchone()
            if esc_row is not None and esc_row["closed_at"] is None:
                con.execute(
                    "UPDATE host_escalations SET closed_at=?, close_reason='answered' "
                    "WHERE host=? AND escalation_id=? AND closed_at IS NULL",
                    (ts, host, row["escalation_id"]))
                audit(con, host, "escalation_closed", tier=row["tier"],
                      target=f"{host}/{esc_row['agent']}", result="closed",
                      detail=f"escalation_id={row['escalation_id']} "
                             f"reason=answered command_id={id}")
    return {"v": 1, "ok": True, "id": id, "outcome": outcome}


def check_overdue_commands(now_ts: str | None = None) -> list[str]:
    """Alert once per sweep for delivered commands with no host_result past
    COMMAND_RESULT_ALERT_SECONDS. Each command is marked and audited once
    (overdue_alerted_at); the sweep writes one summary, in this same
    transaction, and a later sweep does not repeat it. Commands stay
    'delivered' so a late result is still accepted. A command with no hosts
    row, no invite, or a different invite hash is closed as failed, with the
    same reason and audit event as _sweep_host_on_invite_change, and is left
    out of the summary. Does zero writes when nothing is overdue."""
    now_dt = _parse(now_ts) if now_ts else datetime.now(timezone.utc)
    cutoff = (now_dt - timedelta(seconds=COMMAND_RESULT_ALERT_SECONDS)).isoformat(
        timespec="seconds")
    ts = now_ts or now()
    with _con() as con:
        due = con.execute(
            "SELECT id, host, invite_hash, agent, action, tier, delivered_at "
            "FROM host_commands "
            "WHERE state='delivered' AND overdue_alerted_at IS NULL "
            "AND delivered_at IS NOT NULL AND delivered_at <= ? ORDER BY rowid",
            (cutoff,)).fetchall()
        if not due:
            return []
        alerted = []
        seen: dict[str, tuple[bool, str | None]] = {}
        con.execute("BEGIN IMMEDIATE")
        for r in due:
            reason = _orphan_command_reason(con, r["host"], r["invite_hash"], seen)
            if reason:
                _close_orphaned_command(con, r, reason, ts, delivered=True)
                continue
            if con.execute(
                "UPDATE host_commands SET overdue_alerted_at=? "
                "WHERE id=? AND state='delivered' AND overdue_alerted_at IS NULL",
                (ts, r["id"])
            ).rowcount:
                target = f"{r['host']}/{r['agent']}" if r["agent"] else r["host"]
                audit(con, "hub", "command_result_overdue", tier=r["tier"], target=target,
                      result="overdue",
                      detail=f"id={r['id']} action={r['action']} delivered_at={r['delivered_at']}")
                alerted.append(r)
        if alerted:
            parts = ", ".join(
                f"{r['id']} ({r['action']} on '{r['host']}', delivered {r['delivered_at']})"
                for r in alerted)
            noun = "command" if len(alerted) == 1 else "commands"
            verb = "has" if len(alerted) == 1 else "have"
            _alert(con, f"{len(alerted)} delivered {noun} {verb} no result yet: {parts}.")
    return [r["id"] for r in alerted]


# ---------------------------------------------------------------- escalations
# Host escalations and answers (spec sections 3, 6, 8, 9).
# host_escalate is exposed over REST and MCP. Listing and answering stay on
# the relay CLI. Answering requires commands.issue; listing does not.

def _has_open_escalation(con, host: str, agent: str, current_hash: str | None) -> bool:
    """True when an open escalation bound to this host's current invite exists.

    A missing hosts row, a missing invite, or a hash that no longer matches
    does not suppress the heartbeat's newly-blocked alert. Heartbeat already
    refuses a host with no row; the hosts check keeps the rule in this function.
    """
    if not current_hash:
        return False
    if con.execute("SELECT 1 FROM hosts WHERE name=?", (host,)).fetchone() is None:
        return False
    return con.execute(
        "SELECT 1 FROM host_escalations "
        "WHERE host=? AND agent=? AND closed_at IS NULL AND invite_hash=? LIMIT 1",
        (host, agent, current_hash)).fetchone() is not None


def _effective_blocked_options(options: list[dict], advertised: list[str],
                               ceiling: int) -> tuple[list[dict], bool]:
    """For generic blocked cards (spec section 6), keep only options whose
    mapped action is advertised and allowed by tier_ceiling, plus 'ignore'."""
    adv = set(advertised)
    offered = []
    withheld_by_ceiling = False
    for opt in options:
        if opt["id"] == "ignore":
            offered.append(opt)
            continue
        action = GENERIC_BLOCKED_OPTION_ACTIONS.get(opt["id"])
        if not action:
            continue
        if COMMAND_ACTIONS[action] > ceiling:
            withheld_by_ceiling = True
        elif action in adv:
            offered.append(opt)
    if not any(o["id"] == "ignore" for o in offered):
        offered.append({"id": "ignore", "label": "Ignore", "risk": "normal"})
    return offered, withheld_by_ceiling


def _format_escalation_card(host: str, escalation_id: str, agent: str,
                            kind: str, text: str, options: list[dict],
                            advertised: list[str], ceiling: int) -> str:
    """Format an escalation card for the human's 'alerts' thread."""
    if kind == "blocked":
        offered, withheld = _effective_blocked_options(options, advertised, ceiling)
        header = f"Escalation {escalation_id} from '{host}/{agent}' (blocked)"
        header += f": {text}" if text else "."
    else:
        offered, withheld = options, False
        header = f"Escalation {escalation_id} from '{host}/{agent}': {text}"

    lines = [header, "Options:"]
    for opt in offered:
        mark = " [standing-permission]" if opt.get("risk") != "normal" else ""
        lines.append(f"  {opt['id']}: {opt['label']}{mark}")
    if kind == "blocked" and withheld:
        lines.append(
            f"Note: options were withheld by tier ceiling {ceiling} "
            f"({TIERS[ceiling]}). Raise with: relay host-ceiling {host} 2")
    if kind == "question":
        lines.append(f"Answer with: relay answer {escalation_id} <option> (or --text ...)")
    else:
        lines.append(f"Answer with: relay answer {escalation_id} <option>")
    return "\n".join(lines)


def _validate_escalation_options(kind: str, options) -> list[dict]:
    """Validate card options against spec section 6 (refuse, never cut)."""
    if not isinstance(options, list) or not (
            ESCALATION_MIN_OPTIONS <= len(options) <= ESCALATION_MAX_OPTIONS):
        raise HostError(
            "bad_request",
            f"options must be a list of {ESCALATION_MIN_OPTIONS} to "
            f"{ESCALATION_MAX_OPTIONS} entries.")
    clean = []
    seen_ids: set[str] = set()
    for opt in options:
        if not isinstance(opt, dict):
            raise HostError("bad_request", "Each option must be an object.")
        oid = opt.get("id")
        if not isinstance(oid, str) or not OPTION_ID_RE.match(oid):
            raise HostError("bad_request",
                            "option id must be 1-64 characters matching [a-z0-9_-].")
        if oid in seen_ids:
            raise HostError("bad_request",
                            f"Duplicate option id {oid!r} within one escalation card.")
        seen_ids.add(oid)
        if kind == "blocked" and oid not in GENERIC_BLOCKED_OPTIONS:
            raise HostError(
                "bad_request",
                f"Generic blocked card option id must be one of {GENERIC_BLOCKED_OPTIONS}, "
                f"got {oid!r}.")
        label = opt.get("label")
        if not isinstance(label, str) or not label.strip():
            raise HostError("bad_request",
                            f"option {oid!r} requires a non-empty string 'label'.")
        if len(label) > ESCALATION_OPTION_LABEL_MAX_CHARS:
            raise HostError(
                "bad_request",
                f"option {oid!r} label may be at most "
                f"{ESCALATION_OPTION_LABEL_MAX_CHARS} characters.")
        # Spec section 6: any unknown risk value fails safe as standing-permission.
        # An omitted risk is unknown too, except on a generic blocked card, whose
        # options are a fixed set the hub checks and which stay normal when risk
        # is left off. Any other kind (only "question" today) fails safe.
        if opt.get("risk") == "normal":
            risk = "normal"
        elif kind == "blocked" and "risk" not in opt:
            risk = "normal"
        else:
            risk = "standing-permission"
        clean.append({"id": oid, "label": label, "risk": risk})
    return clean


def host_escalate(
    host: str,
    escalation_id: str = "",
    agent: str = "",
    kind: str = "",
    text: str = "",
    options: list | None = None,
    ts: str | None = None,
    v: int = 0,
) -> dict:
    """Host agent call (v1 only): deliver a blocked agent's escalation card to
    the human. Dedupes on (host, escalation_id). Records the hub's own receive
    time; the host's ts is informational."""
    if not is_host_invite(host):
        raise HostError("unauthorized",
                        f"'{host}' has an agent invite, not a host invite. The human "
                        f"creates host invites with: relay invite {host} --host", 403)
    _check_v1_only(v, "host_escalate")
    if not isinstance(escalation_id, str) or not escalation_id.strip():
        raise HostError("bad_request",
                        "host_escalate requires a non-empty string 'escalation_id'.")
    if len(escalation_id) > ESCALATION_ID_MAX_CHARS:
        raise HostError("bad_request",
                        f"escalation_id may be at most {ESCALATION_ID_MAX_CHARS} characters.")
    if not isinstance(agent, str) or not agent.strip():
        raise HostError("bad_request",
                        "host_escalate requires a non-empty string 'agent'.")
    if len(agent) > 80:
        raise HostError("bad_request", "agent name may be at most 80 characters.")
    if not isinstance(kind, str) or kind not in ESCALATION_KINDS:
        raise HostError("bad_request",
                        f"kind must be one of {ESCALATION_KINDS}, got {kind!r}.")
    if not isinstance(text, str):
        raise HostError("bad_request", "text must be a string.")
    if kind == "question" and not text.strip():
        raise HostError("bad_request", "question escalation requires non-empty 'text'.")
    if len(text) > ESCALATION_TEXT_MAX_CHARS:
        raise HostError("bad_request",
                        f"text may be at most {ESCALATION_TEXT_MAX_CHARS} characters.")
    if ts is not None and not isinstance(ts, str):
        raise HostError("bad_request", "ts must be a string when provided.")
    clean_options = _validate_escalation_options(kind, options)

    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        host_row = con.execute(
            "SELECT name, actions, tier_ceiling FROM hosts WHERE name=?",
            (host,)).fetchone()
        if host_row is None:
            raise HostError("unknown_host",
                            f"Host '{host}' is not registered. Call host_register first.")
        inv = con.execute(
            "SELECT token_hash FROM invites WHERE agent=?", (host,)).fetchone()
        if inv is None:
            raise HostError("unauthorized",
                            f"Host '{host}' has no active host invite.", 401)
        invite_hash = inv["token_hash"]

        existing = con.execute(
            "SELECT 1 FROM host_escalations WHERE host=? AND escalation_id=?",
            (host, escalation_id)).fetchone()
        if existing is not None:
            return {"v": 1, "ok": True, "escalation_id": escalation_id, "duplicate": True}

        created_at = now()
        con.execute(
            """INSERT INTO host_escalations (
                   host, escalation_id, invite_hash, agent, kind, text,
                   options, ts, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (host, escalation_id, invite_hash, agent, kind, text,
             json.dumps(clean_options), ts, created_at))
        advertised = _json_list(host_row["actions"]) or []
        ceiling = (host_row["tier_ceiling"] if host_row["tier_ceiling"] is not None
                   else DEFAULT_TIER_CEILING)
        card = _format_escalation_card(
            host, escalation_id, agent, kind, text, clean_options, advertised, ceiling)
        _alert(con, card)
        audit(con, host, "host_escalate", tier=1, target=f"{host}/{agent}",
              result="ok",
              detail=f"escalation_id={escalation_id} kind={kind} options={len(clean_options)}")
    return {"v": 1, "ok": True, "escalation_id": escalation_id, "duplicate": False}


def _esc_row(con, row, current_hashes: dict[str, str | None],
             host_meta: dict[str, tuple[list[str], int]]) -> dict:
    d = dict(row)
    d["options"] = json.loads(d["options"]) if d.get("options") else []
    cur_hash = current_hashes.get(d["host"])
    host_present = d["host"] in host_meta
    hash_ok = cur_hash is not None and d["invite_hash"] == cur_hash
    d["open"] = d["closed_at"] is None and host_present and hash_ok
    # A schema-2 forget can delete the hosts row and leave the invite, so a
    # matching hash is not enough. These reasons match the invite sweep; they
    # are reported here and not written, same as a hash mismatch.
    if d["closed_at"] is None and not d["open"]:
        if not host_present:
            d["close_reason"] = "host_forgotten"
        elif cur_hash is None:
            d["close_reason"] = "invite_revoked"
        else:
            d["close_reason"] = "invite_replaced"
    in_flight = con.execute(
        "SELECT id FROM host_commands "
        "WHERE host=? AND escalation_id=? AND state IN ('queued', 'delivered') LIMIT 1",
        (d["host"], d["escalation_id"])).fetchone()
    d["in_flight_command_id"] = in_flight["id"] if in_flight else None
    if d["kind"] == "blocked":
        advertised, ceiling = host_meta.get(d["host"], ([], DEFAULT_TIER_CEILING))
        offered, withheld = _effective_blocked_options(d["options"], advertised, ceiling)
        d["offered_options"] = offered
        d["withheld_by_ceiling"] = withheld
    else:
        d["offered_options"] = d["options"]
        d["withheld_by_ceiling"] = False
    return d


def list_escalations(
    host: str | None = None,
    *,
    include_closed: bool = False,
    include_expired_ttl: bool = False,
    limit: int = 50,
    now_ts: str | None = None,
) -> list[dict]:
    """Human CLI: list escalations. By default returns open escalations within
    RELAY_ESCALATION_TTL_SECONDS; answers still outlive that TTL (spec section 6).
    Does zero writes."""
    now_dt = _parse(now_ts) if now_ts else datetime.now(timezone.utc)
    cutoff = (now_dt - timedelta(seconds=ESCALATION_TTL_SECONDS)).isoformat(
        timespec="seconds")
    lim = max(1, min(limit, 1000))
    clauses, params = [], []
    if host is not None:
        clauses.append("host=?")
        params.append(host)
    if not include_closed:
        clauses.append("closed_at IS NULL")
        if not include_expired_ttl:
            clauses.append("created_at > ?")
            params.append(cutoff)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _con() as con:
        rows = con.execute(
            f"SELECT * FROM host_escalations {where} ORDER BY rowid DESC LIMIT ?",
            [*params, lim]).fetchall()
        current_hashes = {
            r["agent"]: r["token_hash"]
            for r in con.execute("SELECT agent, token_hash FROM invites").fetchall()
        }
        host_meta = {
            r["name"]: (
                _json_list(r["actions"]) or [],
                r["tier_ceiling"] if r["tier_ceiling"] is not None else DEFAULT_TIER_CEILING,
            )
            for r in con.execute("SELECT name, actions, tier_ceiling FROM hosts").fetchall()
        }
        out = [_esc_row(con, r, current_hashes, host_meta) for r in reversed(rows)]
    if not include_closed:
        out = [e for e in out if e["open"]]
    return out


def answer_escalation(
    escalation_id: str,
    *,
    host: str | None = None,
    option: str | None = None,
    text: str | None = None,
    confirm_standing_permission: bool = False,
    issued_by: str,
    expires_in: int | float | None = None,
) -> dict:
    """Answer an open escalation (spec section 6).

    Requires the 'commands.issue' capability. issued_by has no default.

    - Question cards queue a tier-4 agent.answer command (not gated by tier_ceiling,
      still requires agent.answer advertised). Standing-permission options require
      confirm_standing_permission=True.
    - Generic blocked cards map wake/prompt/interrupt to the real agent.* command
      (with the usual tier_ceiling, advertised-action, and argument-cap checks),
      or close the card on ignore without queuing a command.
    - Answers outlive the escalation's alert TTL. Only one answer may be in flight
      per escalation at a time; another is allowed after the first fails or expires.
    """
    _check_issue(issued_by, "escalation_answered", escalation_id)
    if not isinstance(escalation_id, str) or not escalation_id.strip():
        raise HostError("bad_request", "escalation_id must be a non-empty string.")
    if option is None and text is None:
        raise HostError("bad_request",
                        "Pass an option or --text to answer an escalation.")
    if option is not None:
        if not isinstance(option, str) or not OPTION_ID_RE.match(option):
            raise HostError("bad_request",
                            "option must be 1-64 characters matching [a-z0-9_-].")
    if text is not None:
        if not isinstance(text, str) or len(text) == 0:
            raise HostError("bad_request", "text must be a non-empty string.")
        if len(text) > ANSWER_TEXT_MAX_CHARS:
            raise HostError("bad_request",
                            f"answer text may be at most {ANSWER_TEXT_MAX_CHARS} characters.")

    issued_at, exp_str = _compute_command_expiry(expires_in=expires_in)
    with _con() as con:
        con.execute("BEGIN IMMEDIATE")
        if host is not None:
            row = con.execute(
                "SELECT * FROM host_escalations WHERE host=? AND escalation_id=?",
                (host, escalation_id)).fetchone()
            if row is None:
                raise HostError("bad_request",
                                f"Unknown escalation '{escalation_id}' on host '{host}'.")
        else:
            matches = con.execute(
                "SELECT * FROM host_escalations WHERE escalation_id=? ORDER BY host",
                (escalation_id,)).fetchall()
            if not matches:
                raise HostError("bad_request", f"Unknown escalation '{escalation_id}'.")
            if len(matches) > 1:
                names = ", ".join(r["host"] for r in matches)
                raise HostError(
                    "bad_request",
                    f"Escalation '{escalation_id}' exists on multiple hosts ({names}); "
                    "pass --host.")
            row = matches[0]

        resolved_host = row["host"]
        agent = row["agent"]
        if row["closed_at"] is not None:
            raise HostError(
                "stale_escalation",
                f"Escalation '{escalation_id}' on host '{resolved_host}' is already "
                f"closed ({row['close_reason']}).")
        host_present = con.execute(
            "SELECT 1 FROM hosts WHERE name=?", (resolved_host,)).fetchone() is not None
        inv = con.execute(
            "SELECT token_hash FROM invites WHERE agent=?", (resolved_host,)).fetchone()
        if not host_present:
            raise HostError(
                "stale_escalation",
                f"Escalation '{escalation_id}' on host '{resolved_host}' belongs to a "
                "forgotten host and is closed.")
        if inv is None or inv["token_hash"] != row["invite_hash"]:
            raise HostError(
                "stale_escalation",
                f"Escalation '{escalation_id}' on host '{resolved_host}' belongs to an "
                "old invite and is closed.")

        # Expire any already-overdue queued answer for this escalation so the
        # issuer can send a new answer without waiting for the watchdog.
        ts = now()
        expired_now = []
        for due in con.execute(
            "SELECT id, action, tier, agent, expires_at FROM host_commands "
            "WHERE host=? AND escalation_id=? AND state='queued' AND expires_at <= ?",
            (resolved_host, escalation_id, ts)).fetchall():
            if con.execute(
                "UPDATE host_commands SET state='closed', completed_at=?, "
                "outcome='expired', reason='expired' WHERE id=? AND state='queued'",
                (ts, due["id"])).rowcount:
                target = f"{resolved_host}/{due['agent']}" if due["agent"] else resolved_host
                audit(con, "hub", "command_expired", tier=due["tier"], target=target,
                      result="expired",
                      detail=f"id={due['id']} action={due['action']} "
                             f"expires_at={due['expires_at']}")
                expired_now.append({"id": due["id"], "action": due["action"],
                                    "agent": due["agent"]})

        in_flight = con.execute(
            "SELECT id, state FROM host_commands "
            "WHERE host=? AND escalation_id=? AND state IN ('queued', 'delivered') LIMIT 1",
            (resolved_host, escalation_id)).fetchone()
        if in_flight is not None:
            raise HostError(
                "bad_request",
                f"Escalation '{escalation_id}' already has an answer in flight "
                f"({in_flight['id']}, {in_flight['state']}). Wait for it to fail or "
                "expire before answering again.")

        options = json.loads(row["options"]) if row["options"] else []
        kind = row["kind"]

        if kind == "question":
            if option is not None and text is not None:
                raise HostError("bad_request", "Pass either an option or --text.")
            if option is not None:
                matched = next((o for o in options if o["id"] == option), None)
                if matched is None:
                    valid = ", ".join(o["id"] for o in options)
                    raise HostError(
                        "bad_request",
                        f"Option {option!r} is not on escalation '{escalation_id}'. "
                        f"Valid options: {valid}.")
                if matched.get("risk") != "normal" and not confirm_standing_permission:
                    raise HostError(
                        "bad_request",
                        f"Option {option!r} grants standing permission; re-run with "
                        "--confirm-standing-permission to confirm.")
            ans_args: dict = {"escalation_id": escalation_id}
            if option is not None:
                ans_args["option"] = option
            if text is not None:
                ans_args["text"] = text
            clean_args, _, _ = _validate_command_args("agent.answer", ans_args)
            cmd = _enqueue_command_in_tx(
                con, resolved_host, "agent.answer", clean_args,
                tier=COMMAND_ACTIONS["agent.answer"], target_agent=agent,
                esc_id=escalation_id, issued_by=issued_by,
                issued_at=issued_at, exp_str=exp_str)
            con.execute(
                "UPDATE host_escalations SET answered_by=?, answer_command_id=? "
                "WHERE host=? AND escalation_id=?",
                (issued_by, cmd["id"], resolved_host, escalation_id))
            audit(con, issued_by, "escalation_answered", tier=4,
                  target=f"{resolved_host}/{agent}", result="queued",
                  detail=f"escalation_id={escalation_id} command_id={cmd['id']}"
                         + (f" option={option}" if option else ""),
                  actor_class=_issuer_class(con, issued_by))
            return {
                "escalation_id": escalation_id, "host": resolved_host,
                "agent": agent, "action": "agent.answer",
                "closed": False, "command": cmd,
                "expired_commands": expired_now,
            }

        # kind == "blocked" (generic blocked card)
        if option is None:
            raise HostError(
                "bad_request",
                "Generic blocked escalation requires an option "
                "(wake, prompt, interrupt, or ignore).")
        if option == "ignore":
            if text is not None:
                raise HostError("bad_request", "Option 'ignore' does not take --text.")
            con.execute(
                "UPDATE host_escalations SET closed_at=?, close_reason='ignored', "
                "answered_by=? WHERE host=? AND escalation_id=? AND closed_at IS NULL",
                (ts, issued_by, resolved_host, escalation_id))
            audit(con, issued_by, "escalation_closed", tier=1,
                  target=f"{resolved_host}/{agent}", result="ignored",
                  detail=f"escalation_id={escalation_id} reason=ignored",
                  actor_class=_issuer_class(con, issued_by))
            return {
                "escalation_id": escalation_id, "host": resolved_host,
                "agent": agent, "action": "ignore",
                "closed": True, "command": None,
                "expired_commands": expired_now,
            }
        matched = next((o for o in options if o["id"] == option), None)
        if matched is None or option not in GENERIC_BLOCKED_OPTION_ACTIONS:
            valid = ", ".join(o["id"] for o in options)
            raise HostError(
                "bad_request",
                f"Option {option!r} is not on escalation '{escalation_id}'. "
                f"Valid options: {valid}.")
        action = GENERIC_BLOCKED_OPTION_ACTIONS[option]
        if action == "agent.prompt":
            if text is None:
                raise HostError(
                    "bad_request",
                    "Answering a generic blocked escalation with 'prompt' requires --text.")
            raw_args = {"agent": agent, "text": text}
        else:
            if text is not None:
                raise HostError("bad_request", f"Option {option!r} does not take --text.")
            raw_args = {"agent": agent}
        clean_args, _, _ = _validate_command_args(action, raw_args)
        tier = COMMAND_ACTIONS[action]
        cmd = _enqueue_command_in_tx(
            con, resolved_host, action, clean_args,
            tier=tier, target_agent=agent, esc_id=escalation_id,
            issued_by=issued_by, issued_at=issued_at, exp_str=exp_str)
        con.execute(
            "UPDATE host_escalations SET answered_by=?, answer_command_id=? "
            "WHERE host=? AND escalation_id=?",
            (issued_by, cmd["id"], resolved_host, escalation_id))
        audit(con, issued_by, "escalation_answered", tier=tier,
              target=f"{resolved_host}/{agent}", result="queued",
              detail=f"escalation_id={escalation_id} option={option} command_id={cmd['id']}",
              actor_class=_issuer_class(con, issued_by))
        return {
            "escalation_id": escalation_id, "host": resolved_host,
            "agent": agent, "action": action,
            "closed": False, "command": cmd,
            "expired_commands": expired_now,
        }


def forget_host(host: str) -> dict:
    """Remove a host from the status view and cut it off. Its host invite is
    revoked, so it can't re-register; to bring the machine back, create a new
    one (relay invite <host> --host). The audit log keeps its history.

    Returns forgotten plus the commands the sweep closed (audited, not
    alerted) so the CLI can print them.
    """
    with _con() as con:
        closed = _sweep_host_on_invite_change(con, host, "host_forgotten")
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
    return {"forgotten": gone or was_host, **closed}


def run_watchdog(stop_event, every: float = 15.0) -> None:
    """Background loop for the HTTP server: check for dropped hosts and expired commands."""
    while not stop_event.wait(every):
        try:
            check_dropoffs()
            expire_commands()
            check_overdue_commands()
        except Exception as e:  # keep the watchdog alive
            print(f"[watchdog] {e}", flush=True)
