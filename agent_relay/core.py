"""Relay logic: everything the MCP tools and REST endpoints call.

All state lives in one SQLite file so that several relay processes
(e.g. one HTTP server plus a stdio copy launched by a harness) share it.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("RELAY_DB", ROOT / "relay.db"))
BRIEF_PATH = Path(os.environ.get("RELAY_BRIEF", ROOT / "brief.md"))
LESSONS_PATH = os.environ.get("RELAY_LESSONS_PATH")  # optional, e.g. an Obsidian note
EXPORT_DIR = Path(os.environ.get("RELAY_EXPORT_DIR", ROOT / "exports"))
CLAIM_HOURS = float(os.environ.get("RELAY_CLAIM_HOURS", "4"))  # claims expire after this

HUMAN = "human"
EVENT_KINDS = ("decision", "lesson", "mistake", "task_done", "blocker", "note")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY, role TEXT, harness TEXT,
    brief_seen TEXT, joined_at TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT, recipients TEXT,
    thread TEXT, body TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS reads (
    agent TEXT, message_id INTEGER, PRIMARY KEY (agent, message_id));
CREATE TABLE IF NOT EXISTS claims (
    resource TEXT PRIMARY KEY, agent TEXT, note TEXT, claimed_at TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, kind TEXT, task TEXT,
    summary TEXT, details TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, proposal TEXT,
    status TEXT DEFAULT 'pending', created_at TEXT);
CREATE TABLE IF NOT EXISTS standby (
    agent TEXT PRIMARY KEY, since TEXT, until TEXT);
CREATE TABLE IF NOT EXISTS invites (
    agent TEXT PRIMARY KEY, token_hash TEXT UNIQUE, created_at TEXT);
CREATE TABLE IF NOT EXISTS core_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS identity_classes (identity TEXT PRIMARY KEY, class TEXT);
CREATE TABLE IF NOT EXISTS class_capabilities (
    class TEXT, capability TEXT, PRIMARY KEY (class, capability));
CREATE TABLE IF NOT EXISTS identity_capabilities (
    identity TEXT, capability TEXT, granted_at TEXT, PRIMARY KEY (identity, capability));
CREATE TABLE IF NOT EXISTS message_grants (
    sender TEXT, recipient TEXT, thread TEXT NOT NULL DEFAULT '',
    granted_at TEXT, source TEXT, PRIMARY KEY (sender, recipient, thread));
CREATE TABLE IF NOT EXISTS core_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT, actor_class TEXT,
    action TEXT, target TEXT, result TEXT, detail TEXT);
"""
# The messaging matrix (#8) uses the last six tables. They're new tables only,
# so an older relay still runs on this database; it just doesn't enforce the
# matrix (it fails open until the relay is upgraded again).

STANDBY_HINT = ("Handle these, then call wait_for_messages again to stay on "
                "standby, unless human told you to stop.")
STANDBY_TIMEOUT_HINT = ("No new messages. Call wait_for_messages again to keep "
                        "standing by, unless human told you to stop.")


class RelayError(Exception):
    """An error the calling agent should read and act on."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    # Seed the owner's capabilities only when missing: an INSERT OR IGNORE
    # would take the write lock on every connection, reads too.
    have = {r[0] for r in con.execute(
        "SELECT capability FROM class_capabilities WHERE class='owner'")}
    missing = [cap for cap in OWNER_CAPABILITIES if cap not in have]
    if missing:
        con.executemany("INSERT OR IGNORE INTO class_capabilities VALUES ('owner', ?)",
                        [(cap,) for cap in missing])
        con.commit()
    return con


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------- brief

def _read(path: Path | str | None, label: str) -> str:
    """UTF-8 text, with a leading BOM removed. A missing file is empty.

    Anything else becomes a RelayError. `label` is the only name in that
    message ("The brief", or the lessons file): agents see it, including
    remote ones, so it must not include the path on this machine.
    """
    if path and Path(path).is_file():
        try:
            return Path(path).read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            raise RelayError(
                f"{label} isn't valid UTF-8. Ask the human to save it as UTF-8.") from None
    return ""


def brief_text() -> str:
    text = _read(BRIEF_PATH, "The brief") or (
        "(No brief yet. The human creates it by copying brief.example.md to "
        "brief.md in the relay folder. Ask human if you need direction.)")
    lessons = _read(LESSONS_PATH, "The lessons file (RELAY_LESSONS_PATH)")
    if lessons.strip():
        text += "\n\n---\n\n# Lessons from past work\n\n" + lessons
    return text


def brief_version() -> str:
    return hashlib.sha256(brief_text().encode()).hexdigest()[:12]


def _agent(con, name: str) -> sqlite3.Row:
    row = con.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    if row is None:
        raise RelayError(f"'{name}' is not registered. Call register first.")
    con.execute("UPDATE agents SET last_seen=? WHERE name=?", (now(), name))
    return row


def _require_current_brief(con, name: str) -> None:
    row = _agent(con, name)
    if row["brief_seen"] != brief_version():
        raise RelayError(
            "The project brief is new or has changed since you last read it. "
            "Call get_brief, then retry.")


# ---------------------------------------------------------------- invites
# Each agent gets its own secret. Requests made with it are bound to that
# agent's name, so agents can't speak as each other. Only hashes are stored.

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_invite(agent: str) -> str:
    """Create (or replace) an agent's secret and return it. Shown once."""
    if not NAME_RE.match(agent) or agent in (HUMAN, "all"):
        raise RelayError("Name must be 1-40 letters, digits, '_', '.', '-' "
                         "and not 'human' or 'all'.")
    token = secrets.token_urlsafe(24)
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO invites VALUES (?,?,?)",
                    (agent, _hash(token), now()))
    return token


def revoke_invite(agent: str) -> bool:
    with _db() as con:
        return con.execute("DELETE FROM invites WHERE agent=?", (agent,)).rowcount > 0


def list_invites() -> list[dict]:
    with _db() as con:
        return _rows(con.execute("SELECT agent, created_at FROM invites ORDER BY agent"))


def agent_for_token(token: str) -> str | None:
    if not token:
        return None
    with _db() as con:
        row = con.execute("SELECT agent FROM invites WHERE token_hash=?",
                          (_hash(token),)).fetchone()
    return row["agent"] if row else None


# ---------------------------------------------------------------- agents

def register(agent: str, role: str = "", harness: str = "") -> dict:
    if not NAME_RE.match(agent) or agent in (HUMAN, "all"):
        raise RelayError("Name must be 1-40 letters, digits, '_', '.', '-' "
                         "and not 'human' or 'all'.")
    with _db() as con:
        con.execute(
            """INSERT INTO agents (name, role, harness, joined_at, last_seen)
               VALUES (?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET role=excluded.role,
               harness=excluded.harness, last_seen=excluded.last_seen""",
            (agent, role, harness, now(), now()))
    return {"registered": agent,
            "next_step": "Call get_brief before doing anything else.",
            "agents": list_agents()}


def list_agents() -> list[dict]:
    with _db() as con:
        return _rows(con.execute(
            "SELECT a.name, a.role, a.harness, a.last_seen, "
            "CASE WHEN s.until > ? THEN s.since END AS on_standby_since "
            "FROM agents a LEFT JOIN standby s ON s.agent = a.name ORDER BY a.name",
            (now(),)))


def get_brief(agent: str) -> dict:
    with _db() as con:
        _agent(con, agent)
        version = brief_version()
        con.execute("UPDATE agents SET brief_seen=? WHERE name=?", (version, agent))
    return {"version": version, "brief": brief_text()}


def propose_brief_change(agent: str, proposal: str) -> dict:
    with _db() as con:
        _agent(con, agent)
        cur = con.execute(
            "INSERT INTO proposals (agent, proposal, created_at) VALUES (?,?,?)",
            (agent, proposal, now()))
    return {"proposal_id": cur.lastrowid,
            "status": "pending: the human decides whether to change the brief"}


# ---------------------------------------------------------------- messaging matrix
# Who may message whom (#8). Off by default; strict mode makes it deny-by-default
# for agents. Identity classes and capabilities are data: no row in
# identity_classes means class "agent", except the "human" alias, which is the
# first "owner". Owner-class identities are reachable by anyone and may reach
# anyone. Changing the matrix requires the 'matrix.manage' capability.
# Issuing host commands requires 'commands.issue'. Both are seeded on
# 'owner' as rows in class_capabilities, not as a schema change: a database
# from before either capability gains the missing rows the next time it is
# opened, and an older relay ignores rows it doesn't know. Today only the
# local CLI holds an owner-class credential.

STRICT_STATES = ("on", "off")
OWNER_CAPABILITIES = ("broadcast", "matrix.manage", "commands.issue")


def _setting(con, key: str) -> str | None:
    row = con.execute("SELECT value FROM core_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _put_setting(con, key: str, value: str) -> None:
    con.execute("INSERT OR REPLACE INTO core_settings VALUES (?,?)", (key, value))


def _class_of(con, identity: str) -> str:
    row = con.execute("SELECT class FROM identity_classes WHERE identity=?",
                      (identity,)).fetchone()
    if row:
        return row[0]
    return "owner" if identity == HUMAN else "agent"


def _capabilities(con, identity: str) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT capability FROM class_capabilities WHERE class=? UNION "
        "SELECT capability FROM identity_capabilities WHERE identity=?",
        (_class_of(con, identity), identity))}


def _core_audit(con, actor: str, action: str, target: str = "", result: str = "ok",
                detail: str = "", verified: bool = True, actor_class: str | None = None) -> None:
    """actor_class: given for actors that aren't identities (the relay itself);
    left NULL for unverified callers, whose name is only what they claimed."""
    if actor_class is None and verified:
        actor_class = _class_of(con, actor)
    con.execute("INSERT INTO core_audit (at, actor, actor_class, action, target, result, "
                "detail) VALUES (?,?,?,?,?,?,?)",
                (now(), actor, actor_class, action, target, result, detail))


def strict_mode() -> str:
    """'on', 'off', or 'unset' (never chosen: serve --public will turn it on)."""
    with _db() as con:
        return _setting(con, "strict_mode") or "unset"


def _carry_over(con, actor: str, actor_class: str | None) -> list[list[str]]:
    """Grant one-way each observed direction between registered agents that have
    messaged each other directly. Broadcasts and the human don't count (#8)."""
    agents = {r[0] for r in con.execute("SELECT name FROM agents")}
    directions = set()
    for sender, recipients in con.execute("SELECT DISTINCT sender, recipients FROM messages"):
        names = [r.strip() for r in (recipients or "").split(",") if r.strip()]
        if sender not in agents or "all" in names:
            continue
        directions.update((sender, r) for r in names if r in agents and r != sender)
    carried = []
    for x, y in sorted(directions):
        if con.execute("INSERT OR IGNORE INTO message_grants VALUES (?,?,'',?,?)",
                       (x, y, now(), "carried_over")).rowcount:
            _core_audit(con, actor, "carried_over", f"{x}->{y}", actor_class=actor_class)
            carried.append([x, y])
    return carried


def _check_manage(con, actor: str, action: str, target: str = "") -> str | None:
    """Gate matrix changes on the 'matrix.manage' capability."""
    if actor and "matrix.manage" in _capabilities(con, actor):
        return None
    _core_audit(con, actor or "(unknown)", action, target, "refused",
                "missing capability: matrix.manage", verified=bool(actor))
    return (f"'{actor or '(none)'}' doesn't have the 'matrix.manage' capability. "
            "Only an identity with 'matrix.manage' (owner class; today, the local "
            "relay CLI) can change the messaging matrix.")


def _apply_strict(con, on: bool, actor: str, only_if_unset: bool,
                  actor_class: str | None) -> dict:
    was = _setting(con, "strict_mode") or "unset"
    if only_if_unset and was != "unset":
        return {"strict": was, "changed": False, "carried_over": []}
    state = "on" if on else "off"
    if state == was:
        return {"strict": was, "changed": False, "carried_over": []}
    _put_setting(con, "strict_mode", state)
    _core_audit(con, actor, f"strict_{state}", detail=f"was {was}",
                actor_class=actor_class)
    carried = []
    if on and not _setting(con, "strict_first_on_at"):
        _put_setting(con, "strict_first_on_at", now())
        carried = _carry_over(con, actor, actor_class)
    return {"strict": state, "changed": state != was, "carried_over": carried}


def enable_strict_if_unset() -> dict:
    """For serve --public: turn strict mode on only when it's still unset.
    Never turns strict mode off or overrides the operator's choice."""
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")  # one process decides the first carry-over
        return _apply_strict(con, True, actor="relay", only_if_unset=True,
                             actor_class="relay")


def set_strict(on: bool, actor: str = "") -> dict:
    """Turn strict mode on or off (requires 'matrix.manage'). The first time it
    turns on, pairs that already talked are carried over (only then, so time
    spent off can't widen it later)."""
    refused = None
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")  # one process decides the first carry-over
        refused = _check_manage(con, actor, f"strict_{'on' if on else 'off'}")
        if not refused:
            result = _apply_strict(con, on, actor=actor, only_if_unset=False,
                                   actor_class=None)
    if refused:
        raise RelayError(refused)
    return result


def carried_lines(pairs: list[list[str]]) -> list[str]:
    """How to show carried-over directions when they're created, so the human
    can review them: in local mode their names were self-declared."""
    if not pairs:
        return []
    seen = {(a, b) for a, b in pairs}
    out = ["Carried over from earlier direct messages (observed directions only):"]
    for a, b in pairs:
        out.append(f"  {a} -> {b}")
        if (b, a) not in seen:
            out.append(f"    {b} never messaged {a}; relay allow {b} {a} if you want it")
    out.append("Review these; remove any you don't want with: relay deny <a> <b> --one-way")
    return out


def _check_name(con, name: str) -> None:
    if not NAME_RE.match(name) or name == "all":
        raise RelayError(f"'{name}' isn't an identity name (1-40 letters, digits, "
                         "'_', '.', '-'; not 'all').")
    if _class_of(con, name) == "owner":
        raise RelayError(f"'{name}' is owner-class, so it's always reachable both ways; "
                         "no grant needed.")


def _directions(con, a: str, b: str, one_way: bool) -> list[tuple[str, str]]:
    _check_name(con, a)
    _check_name(con, b)
    if a == b:
        raise RelayError("A grant needs two different identities.")
    return [(a, b)] if one_way else [(a, b), (b, a)]


def _check_broadcast_args(b: str, one_way: bool, broadcast: bool) -> None:
    if broadcast and (b or one_way):
        raise RelayError("--broadcast takes a single name, without a second name "
                         "or --one-way.")
    if not broadcast and not b:
        raise RelayError("Name two identities, or one with --broadcast.")


def allow(a: str, b: str = "", one_way: bool = False, broadcast: bool = False,
          actor: str = "") -> dict:
    """Requires 'matrix.manage': let a message b, and b message a unless one_way.
    broadcast: let a message 'all' instead."""
    target = f"{a}->all" if broadcast else f"{a}->{b}"
    refused = None
    with _db() as con:
        refused = _check_manage(con, actor, "allow", target)
        if not refused:
            _check_broadcast_args(b, one_way, broadcast)
            if broadcast:
                _check_name(con, a)
                con.execute("INSERT OR IGNORE INTO identity_capabilities VALUES (?,?,?)",
                            (a, "broadcast", now()))
                _core_audit(con, actor, "allow", f"{a}->all")
                return {"allowed": [f"{a}->all"]}
            done = []
            for x, y in _directions(con, a, b, one_way):
                con.execute("INSERT INTO message_grants VALUES (?,?,'',?,?) "
                            "ON CONFLICT (sender, recipient, thread) DO UPDATE SET "
                            "granted_at=excluded.granted_at, "
                            "source=excluded.source", (x, y, now(), "human"))
                _core_audit(con, actor, "allow", f"{x}->{y}")
                done.append(f"{x}->{y}")
    if refused:
        raise RelayError(refused)
    return {"allowed": done}


def deny(a: str, b: str = "", one_way: bool = False, broadcast: bool = False,
         thread: str = "", actor: str = "") -> dict:
    """Requires 'matrix.manage': remove grants. Defaults to general-thread grants
    (thread=''), leaving thread-scoped grants alone unless thread is given."""
    target = f"{a}->all" if broadcast else (
        f"{a}->{b}" + (f" (thread {thread})" if thread else ""))
    refused = None
    with _db() as con:
        refused = _check_manage(con, actor, "deny", target)
        if not refused:
            _check_broadcast_args(b, one_way, broadcast)
            if broadcast and thread:
                raise RelayError("--broadcast doesn't take --thread.")
            if broadcast:
                _check_name(con, a)
                gone = con.execute("DELETE FROM identity_capabilities WHERE identity=? AND "
                                   "capability='broadcast'", (a,)).rowcount
                _core_audit(con, actor, "deny", f"{a}->all", detail="" if gone else "had no grant")
                return {"removed": [f"{a}->all"] if gone else []}
            done = []
            for x, y in _directions(con, a, b, one_way):
                gone = con.execute(
                    "DELETE FROM message_grants WHERE sender=? AND recipient=? AND thread=?",
                    (x, y, thread)).rowcount
                label = f"{x}->{y}" + (f" (thread {thread})" if thread else "")
                _core_audit(con, actor, "deny", label, detail="" if gone else "had no grant")
                if gone:
                    done.append(label)
    if refused:
        raise RelayError(refused)
    return {"removed": done}


def list_grants() -> dict:
    with _db() as con:
        return {
            "strict": _setting(con, "strict_mode") or "unset",
            "grants": _rows(con.execute(
                "SELECT sender, recipient, thread, source, granted_at FROM message_grants "
                "ORDER BY sender, recipient, thread")),
            "broadcast": [r[0] for r in con.execute(
                "SELECT identity FROM identity_capabilities WHERE capability='broadcast' "
                "ORDER BY identity")],
        }


def audit_impersonation(actor: str, target: str = "", verified: bool = False) -> None:
    """Record a transport-level attempt to speak as the human. actor is who
    tried: the invite's name when the caller has one, else the name claimed."""
    with _db() as con:
        _core_audit(con, actor, "message_refused", target, "refused",
                    "impersonating the human", verified=verified)


def list_core_audit(limit: int = 50) -> list[dict]:
    with _db() as con:
        rows = _rows(con.execute("SELECT * FROM core_audit ORDER BY id DESC LIMIT ?",
                                 (max(1, min(limit, 1000)),)))
    return rows[::-1]


def _missing_grants(con, sender: str, recipients: list[str], thread: str) -> list[str]:
    """The pairs that stop this message in strict mode, as the human's fix."""
    if _class_of(con, sender) == "owner":
        return []
    missing = []
    for r in recipients:
        if r == "all":
            if "broadcast" not in _capabilities(con, sender):
                missing.append(f"relay allow {sender} --broadcast")
        elif r != sender and _class_of(con, r) != "owner" and not con.execute(
                "SELECT 1 FROM message_grants WHERE sender=? AND recipient=? "
                "AND thread IN ('', ?)", (sender, r, thread)).fetchone():
            missing.append(f"relay allow {sender} {r}")
    return list(dict.fromkeys(missing))  # a recipient named twice gets one hint


# ---------------------------------------------------------------- messages

def send_message(agent: str, to: str, body: str, thread: str = "general",
                 verified: bool = False) -> dict:
    """verified: the sender's name came from an invite (set by the server, never
    by the caller), or the human's own CLI. In strict mode only verified
    identities may send, and nobody unverified may ever send as the human."""
    recipients = [r.strip() for r in to.split(",") if r.strip()]
    if not recipients:
        raise RelayError("'to' needs an agent name, a comma list, or 'all'.")
    refused = None
    with _db() as con:
        strict = _setting(con, "strict_mode") == "on"
        if agent == HUMAN and not verified:
            refused = "Only the human's own relay CLI can send as 'human'."
            _core_audit(con, agent, "message_refused", ",".join(recipients), "refused",
                        "impersonating the human", verified=False)
        elif strict and not verified:
            refused = ("This relay is in strict mode: sending needs your own invite. "
                       "Connect with your invite URL (the human creates one with "
                       "relay invite <name>), then retry.")
            _core_audit(con, agent, "message_refused", ",".join(recipients), "refused",
                        "unverified sender", verified=False)
        else:
            if agent != HUMAN:
                _require_current_brief(con, agent)
            known = {r["name"] for r in con.execute("SELECT name FROM agents")}
            unknown = [r for r in recipients if r not in known | {"all", HUMAN}]
            if unknown:
                raise RelayError(f"Unknown recipient(s): {unknown}. See list_agents.")
            missing = _missing_grants(con, agent, recipients, thread) if strict else []
            if missing:
                refused = ("This relay is in strict mode and the human hasn't allowed "
                           "this message, so nothing was sent (not even to the allowed "
                           "recipients). Ask the human to run: " + "; ".join(missing))
                _core_audit(con, agent, "message_refused", ",".join(recipients), "refused",
                            "; ".join(missing))
            else:
                cur = con.execute(
                    "INSERT INTO messages (sender, recipients, thread, body, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (agent, ",".join(recipients), thread, body, now()))
    if refused:
        raise RelayError(refused)
    return {"sent": cur.lastrowid, "thread": thread, "to": recipients}


_FOR_ME = ("(recipients='all' OR instr(','||recipients||',', ','||:me||',') > 0) "
           "AND sender != :me")


def read_messages(agent: str, thread: str | None = None,
                  include_read: bool = False, limit: int = 50) -> dict:
    with _db() as con:
        row = _agent(con, agent)
        sql = f"SELECT * FROM messages m WHERE {_FOR_ME}"
        if not include_read:
            sql += (" AND NOT EXISTS (SELECT 1 FROM reads r "
                    "WHERE r.agent=:me AND r.message_id=m.id)")
        if thread:
            sql += " AND thread=:thread"
        sql += " ORDER BY id LIMIT :limit"
        msgs = _rows(con.execute(sql, {"me": agent, "thread": thread,
                                       "limit": max(1, min(limit, 200))}))
        con.executemany("INSERT OR IGNORE INTO reads VALUES (?,?)",
                        [(agent, m["id"]) for m in msgs])
        brief_changed = row["brief_seen"] != brief_version()
    out = {"messages": msgs}
    if brief_changed:
        out["notice"] = "The project brief has changed. Call get_brief."
    return out


def unread_count(agent: str) -> int:
    with _db() as con:
        return con.execute(
            f"SELECT COUNT(*) FROM messages m WHERE {_FOR_ME} AND NOT EXISTS "
            "(SELECT 1 FROM reads r WHERE r.agent=:me AND r.message_id=m.id)",
            {"me": agent}).fetchone()[0]


async def wait_for_messages(agent: str, timeout_seconds: int = 240) -> dict:
    """Block until a message for `agent` arrives or the timeout passes.
    While waiting, the agent shows as on standby in list_agents."""
    import asyncio

    timeout = max(1, min(int(timeout_seconds), 600))
    with _db() as con:
        _agent(con, agent)
        start = datetime.now(timezone.utc)
        con.execute("INSERT OR REPLACE INTO standby VALUES (?,?,?)",
                    (agent, start.isoformat(timespec="seconds"),
                     (start + timedelta(seconds=timeout + 5)).isoformat(timespec="seconds")))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        while True:
            if unread_count(agent):
                out = read_messages(agent)
                out["next"] = STANDBY_HINT
                return out
            if loop.time() >= deadline:
                return {"messages": [], "next": STANDBY_TIMEOUT_HINT}
            await asyncio.sleep(1.5)
    finally:
        with _db() as con:
            con.execute("DELETE FROM standby WHERE agent=?", (agent,))


def list_threads() -> list[dict]:
    """Every thread, most recently active first."""
    with _db() as con:
        return _rows(con.execute(
            "SELECT thread, COUNT(*) AS messages, MAX(created_at) AS last_message, "
            "GROUP_CONCAT(DISTINCT sender) AS participants "
            "FROM messages GROUP BY thread ORDER BY last_message DESC"))


def read_thread(thread: str = "general", limit: int = 50) -> list[dict]:
    with _db() as con:
        rows = _rows(con.execute(
            "SELECT * FROM messages WHERE thread=? ORDER BY id DESC LIMIT ?",
            (thread, max(1, min(limit, 500)))))
    return rows[::-1]


# ---------------------------------------------------------------- claims

def _expire_claims(con) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=CLAIM_HOURS)) \
        .isoformat(timespec="seconds")
    con.execute("DELETE FROM claims WHERE claimed_at < ?", (cutoff,))


def claim(agent: str, resource: str, note: str = "") -> dict:
    """Claim (or renew your claim on) a resource. Claims expire after
    RELAY_CLAIM_HOURS unless renewed by claiming again."""
    with _db() as con:
        _require_current_brief(con, agent)
        _expire_claims(con)
        held = con.execute("SELECT * FROM claims WHERE resource=?",
                           (resource,)).fetchone()
        if held and held["agent"] != agent:
            raise RelayError(
                f"'{resource}' is claimed by {held['agent']} since "
                f"{held['claimed_at']} ({held['note']}). Message them or wait.")
        con.execute("INSERT OR REPLACE INTO claims VALUES (?,?,?,?)",
                    (resource, agent, note, now()))
    return {"claimed": resource,
            "expires_in_hours": CLAIM_HOURS,
            "note": "Claim again to renew; release when done."}


def release(agent: str, resource: str, force: bool = False) -> dict:
    with _db() as con:
        held = con.execute("SELECT * FROM claims WHERE resource=?",
                           (resource,)).fetchone()
        if not held:
            return {"released": resource, "note": "was not claimed"}
        if held["agent"] != agent and not force:
            raise RelayError(f"'{resource}' is held by {held['agent']}, not you.")
        con.execute("DELETE FROM claims WHERE resource=?", (resource,))
    return {"released": resource}


def list_claims() -> list[dict]:
    with _db() as con:
        _expire_claims(con)
        return _rows(con.execute("SELECT * FROM claims ORDER BY claimed_at"))


# ---------------------------------------------------------------- events

def log_event(agent: str, kind: str, summary: str, details: str = "",
              task: str = "") -> dict:
    if kind not in EVENT_KINDS:
        raise RelayError(f"kind must be one of {EVENT_KINDS}")
    with _db() as con:
        _require_current_brief(con, agent)
        cur = con.execute(
            "INSERT INTO events (agent, kind, task, summary, details, created_at) "
            "VALUES (?,?,?,?,?,?)", (agent, kind, task, summary, details, now()))
    return {"logged": cur.lastrowid}


def get_digest(since: str = "", fmt: str = "json") -> dict | str:
    """Everything since a timestamp (default: last 24h), for Hermes/EOD."""
    since = since or (datetime.now(timezone.utc) - timedelta(days=1)) \
        .isoformat(timespec="seconds")
    with _db() as con:
        events = _rows(con.execute(
            "SELECT * FROM events WHERE created_at>=? ORDER BY id", (since,)))
        threads = _rows(con.execute(
            "SELECT thread, COUNT(*) AS messages, GROUP_CONCAT(DISTINCT sender) "
            "AS participants FROM messages WHERE created_at>=? GROUP BY thread",
            (since,)))
        proposals = _rows(con.execute(
            "SELECT * FROM proposals WHERE status='pending'"))
    digest = {"since": since, "generated": now(), "events": events,
              "threads": threads, "open_claims": list_claims(),
              "pending_brief_proposals": proposals}
    return digest if fmt == "json" else _digest_md(digest)


def _digest_md(d: dict) -> str:
    out = [f"# Agent relay digest\n\nSince {d['since']} (generated {d['generated']})\n"]
    for kind in EVENT_KINDS:
        items = [e for e in d["events"] if e["kind"] == kind]
        if items:
            heading = {"task_done": "Finished tasks", "mistake": "Mistakes",
                       "decision": "Decisions", "lesson": "Lessons",
                       "blocker": "Blockers", "note": "Notes"}[kind]
            out.append(f"## {heading}\n")
            for e in items:
                task = f" [{e['task']}]" if e["task"] else ""
                out.append(f"- **{e['agent']}**{task}: {e['summary']}")
                if e["details"]:
                    out.append(f"  - {e['details']}")
            out.append("")
    if d["threads"]:
        out.append("## Threads\n")
        out += [f"- {t['thread']}: {t['messages']} messages ({t['participants']})"
                for t in d["threads"]]
        out.append("")
    if d["open_claims"]:
        out.append("## Still claimed\n")
        out += [f"- {c['resource']} by {c['agent']}" for c in d["open_claims"]]
        out.append("")
    if d["pending_brief_proposals"]:
        out.append("## Brief change proposals awaiting you\n")
        out += [f"- #{p['id']} from {p['agent']}: {p['proposal']}"
                for p in d["pending_brief_proposals"]]
    return "\n".join(out)


def export_transcript(thread: str = "general") -> dict:
    msgs = read_thread(thread, limit=500)
    EXPORT_DIR.mkdir(exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", thread)[:60]
    path = EXPORT_DIR / f"{safe}-{datetime.now():%Y%m%d-%H%M%S}.md"
    lines = [f"# Thread: {thread}\n"]
    for m in msgs:
        lines.append(f"**{m['sender']} → {m['recipients']}** ({m['created_at']})\n\n"
                     f"{m['body']}\n")
    path.write_text("\n".join(lines), encoding="utf-8")
    return {"path": str(path), "messages": len(msgs)}
