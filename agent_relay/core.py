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
"""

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
    return con


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------- brief

def _read(path: Path | str | None) -> str:
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8-sig")
    return ""


def brief_text() -> str:
    text = _read(BRIEF_PATH) or (
        "(No brief yet. The human creates it by copying brief.example.md to "
        "brief.md in the relay folder. Ask human if you need direction.)")
    lessons = _read(LESSONS_PATH)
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


# ---------------------------------------------------------------- messages

def send_message(agent: str, to: str, body: str, thread: str = "general") -> dict:
    recipients = [r.strip() for r in to.split(",") if r.strip()]
    if not recipients:
        raise RelayError("'to' needs an agent name, a comma list, or 'all'.")
    with _db() as con:
        if agent != HUMAN:
            _require_current_brief(con, agent)
        known = {r["name"] for r in con.execute("SELECT name FROM agents")}
        unknown = [r for r in recipients if r not in known | {"all", HUMAN}]
        if unknown:
            raise RelayError(f"Unknown recipient(s): {unknown}. See list_agents.")
        cur = con.execute(
            "INSERT INTO messages (sender, recipients, thread, body, created_at) "
            "VALUES (?,?,?,?,?)",
            (agent, ",".join(recipients), thread, body, now()))
    return {"sent": cur.lastrowid, "thread": thread, "to": recipients}


_FOR_ME = ("(recipients='all' OR ','||recipients||',' LIKE '%,'||:me||',%') "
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
