"""Check the hub-side command queue, tier ceiling, expiry, invite sweeps, and CLI.

  RELAY_DB=<same db as the relay> python tests/commands_test.py [http://127.0.0.1:8765]

Works against a local or --public relay. Creates throwaway hosts and cleans
them up at the end, so run it against a test relay.
"""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp.client.client import Client

sys.path.insert(0, ".")
from agent_relay import core, hosts  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RUN = uuid.uuid4().hex[:6]
H1, H2, H3 = f"cmd-h1-{RUN}", f"cmd-h2-{RUN}", f"cmd-h3-{RUN}"
ALL_ACTIONS = list(hosts.COMMAND_ACTIONS)

failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        failures += 1


def expect_host_error(label, fn, *, code=None, status=None):
    try:
        res = fn()
    except hosts.HostError as e:
        ok = (code is None or e.code == code) and (status is None or e.status == status)
        check(label, ok, f"got code={e.code!r} status={e.status} msg={e}")
        return e
    check(label, False, f"expected HostError(code={code!r}), got {res!r}")
    return None


def http_get(path):
    req = urllib.request.Request(BASE + path, method="GET")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def http_post(path, body=None, headers=None, timeout=15):
    data_bytes = json.dumps(body).encode() if body is not None else b"{}"
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(BASE + path, data=data_bytes, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def mcp_data(result):
    if getattr(result, "structuredContent", None) is not None:
        return result.structuredContent.get("result", result.structuredContent)
    text = "".join(getattr(b, "text", "") for b in result.content)
    return json.loads(text) if text else None


def cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "agent_relay", *args],
        capture_output=True, text=True, env=os.environ.copy(), timeout=30,
    )


def alerts_about(needle):
    return [m["body"] for m in core.read_thread(hosts.ALERT_THREAD, 1000) if needle in m["body"]]


def queue(host, action, args=None, **kw):
    kw.setdefault("issued_by", core.HUMAN)
    return hosts.queue_command(host, action, args, **kw)


def ceiling(host, value, **kw):
    kw.setdefault("actor", core.HUMAN)
    return hosts.set_tier_ceiling(host, value, **kw)


def cancel(cmd_id, **kw):
    kw.setdefault("actor", core.HUMAN)
    return hosts.cancel_command(cmd_id, **kw)


def setup_host(name, actions=None):
    token = core.create_invite(name)
    hosts.mark_host_invite(name)
    hosts.host_register(
        name, v=1, name=name, os="linux", host_agent="0.3.0",
        drivers=["herdr"], actions=list(actions) if actions is not None else ALL_ACTIONS,
    )
    return token


async def main():
    t1 = setup_host(H1, ALL_ACTIONS)
    t2 = setup_host(H2, ["status.get"])
    t3 = setup_host(H3, ALL_ACTIONS)

    # --- 1. REST /api and MCP tool list expose NO issuing or answering tools
    code, api_info = http_get(f"/a/{t1}/api")
    rest_tools = set((api_info or {}).get("tools", {}))
    forbidden = {
        "queue_command", "set_tier_ceiling", "cancel_command", "list_commands",
        "get_command", "expire_commands", "answer_escalation", "relay_command",
    }
    check("GET /api has no command-issuing or answering tools",
          code == 200 and rest_tools.isdisjoint(forbidden), (code, rest_tools & forbidden))
    async with Client(f"{BASE}/a/{t1}/mcp") as c:
        mcp_tools = {t.name for t in (await c.list_tools()).tools}
    check("MCP tool list has no command-issuing or answering tools",
          mcp_tools.isdisjoint(forbidden), mcp_tools & forbidden)

    # --- 2. commands.issue gate (no default actor), unregistered host, ceiling gate
    def expect_type_error(label, fn):
        try:
            fn()
            check(label, False, "succeeded unexpectedly")
        except TypeError:
            check(label, True)

    expect_type_error("queue_command has no default actor",
                      lambda: hosts.queue_command(H1, "status.get", {}))
    expect_type_error("set_tier_ceiling has no default actor",
                      lambda: hosts.set_tier_ceiling(H1, 1))
    expect_type_error("cancel_command has no default actor",
                      lambda: hosts.cancel_command("cmd_missing"))

    e = expect_host_error(
        "empty actor cannot queue_command",
        lambda: queue(H1, "status.get", {}, issued_by=""),
        code="unauthorized", status=403,
    )
    check("empty-actor refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    blank = [x for x in hosts.list_audit(50)
             if x["actor"] == "(unknown)" and x["action"] == "command_queued"
             and x["result"] == "refused"]
    check("empty-actor refusal is audited with no class",
          bool(blank) and blank[-1]["actor_class"] is None
          and "commands.issue" in (blank[-1]["detail"] or ""), blank[-1:])

    e = expect_host_error(
        "actor without commands.issue cannot queue_command",
        lambda: queue(H1, "status.get", {}, issued_by="agent-x"),
        code="unauthorized", status=403,
    )
    check("queue refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    e = expect_host_error(
        "actor without commands.issue cannot set_tier_ceiling",
        lambda: ceiling(H1, 2, actor="agent-x"),
        code="unauthorized", status=403,
    )
    check("ceiling refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    e = expect_host_error(
        "actor without commands.issue cannot cancel_command",
        lambda: cancel("cmd_nope", actor="agent-x"),
        code="unauthorized", status=403,
    )
    check("cancel refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    refused = [x for x in hosts.list_audit(200)
               if x["result"] == "refused" and x["actor"] == "agent-x"
               and "commands.issue" in (x["detail"] or "")]
    check("commands.issue refusals are audited with actor_class 'agent'",
          {x["action"] for x in refused} >= {"command_queued", "host_ceiling", "command_cancelled"}
          and all(x["actor_class"] == "agent" for x in refused), refused)

    owner = f"cmd-owner-{RUN}"
    with core._db() as con:
        con.execute("INSERT INTO identity_classes VALUES (?, 'owner')", (owner,))
    try:
        owned = queue(H1, "status.get", {}, issued_by=owner)
        check("owner-class identity not named human can queue_command",
              owned["state"] == "queued" and owned["issued_by"] == owner, owned)
        raised = ceiling(H1, 2, actor=owner)
        check("owner-class identity not named human can set_tier_ceiling",
              raised["tier_ceiling"] == 2, raised)
        ceiling(H1, 1, actor=owner)
        gone = cancel(owned["id"], actor=owner)
        check("owner-class identity not named human can cancel_command",
              gone["state"] == "closed" and gone["reason"] == "cancelled", gone)
        issued = [e for e in hosts.list_audit(50)
                  if e["actor"] == owner and e["result"] != "refused"]
        check("a non-human owner is audited as human, not agent",
              {e["action"] for e in issued} >= {"command_queued", "host_ceiling", "command_cancelled"}
              and all(e["actor_class"] == "human" for e in issued
                      if e["action"] in {"command_queued", "host_ceiling", "command_cancelled"}),
              issued)
    finally:
        with core._db() as con:
            con.execute("DELETE FROM identity_classes WHERE identity=?", (owner,))

    with core._db() as con:
        con.execute("DELETE FROM class_capabilities WHERE class='owner' "
                    "AND capability='commands.issue'")
    with core._db() as con:
        caps = {r[0] for r in con.execute(
            "SELECT capability FROM class_capabilities WHERE class='owner'")}
    check("an existing database gains commands.issue on open",
          "commands.issue" in caps, caps)

    expect_host_error(
        "unregistered host refused with unknown_host",
        lambda: queue(f"no-such-{RUN}", "status.get", {}),
        code="unknown_host",
    )
    expect_host_error(
        "action not advertised by host refused with unsupported_action",
        lambda: queue(H2, "agent.wake", {"agent": "scribe"}),
        code="unsupported_action",
    )
    expect_host_error(
        "action above default ceiling 1 refused with unauthorized",
        lambda: queue(H1, "agent.wake", {"agent": "scribe"}),
        code="unauthorized", status=403,
    )

    # --- 3. Tier 4 ignores ceiling (works at ceiling 1), still needs agent.answer advertised
    c_ans = queue(
        H1, "agent.answer", {"escalation_id": "esc_1", "option": "yes"},
    )
    check("tier 4 (agent.answer) ignores ceiling 1",
          c_ans["tier"] == 4 and c_ans["state"] == "queued" and c_ans["escalation_id"] == "esc_1",
          c_ans)
    expect_host_error(
        "tier 4 still requires agent.answer to be advertised",
        lambda: queue(H2, "agent.answer", {"escalation_id": "esc_1", "option": "yes"}),
        code="unsupported_action",
    )
    cancel(c_ans["id"])

    # --- 4. Action & argument validation against spec §5 table
    ceiling(H1, 3)

    expect_host_error(
        "unknown action refused with bad_request",
        lambda: queue(H1, "agent.reboot", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "status.get refuses unexpected args",
        lambda: queue(H1, "status.get", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.wake requires agent",
        lambda: queue(H1, "agent.wake", {}),
        code="bad_request",
    )
    expect_host_error(
        "agent.wake refuses extra keys",
        lambda: queue(H1, "agent.wake", {"agent": "scribe", "extra": 1}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt requires text",
        lambda: queue(H1, "agent.prompt", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt refuses bool timeout_s",
        lambda: queue(H1, "agent.prompt",
                                    {"agent": "scribe", "text": "hi", "timeout_s": True}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt refuses timeout_s below 1",
        lambda: queue(H1, "agent.prompt",
                                    {"agent": "scribe", "text": "hi", "timeout_s": 0}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt refuses timeout_s above 3600",
        lambda: queue(H1, "agent.prompt",
                                    {"agent": "scribe", "text": "hi", "timeout_s": 3601}),
        code="bad_request",
    )
    c_timeout = queue(H1, "agent.prompt",
                      {"agent": "scribe", "text": "hi", "timeout_s": 3600})
    c_timeout_min = queue(H1, "agent.prompt",
                          {"agent": "scribe", "text": "hi", "timeout_s": 1})
    c_timeout_whole = queue(H1, "agent.prompt",
                            {"agent": "scribe", "text": "hi", "timeout_s": 30.0})
    check("agent.prompt accepts timeout_s at 1 and 3600, and stores a whole float as an int",
          c_timeout["args"]["timeout_s"] == 3600
          and c_timeout_min["args"]["timeout_s"] == 1
          and c_timeout_whole["args"]["timeout_s"] == 30
          and type(c_timeout_whole["args"]["timeout_s"]) is int)
    cancel(c_timeout["id"])
    cancel(c_timeout_min["id"])
    cancel(c_timeout_whole["id"])
    expect_host_error(
        "agent.prompt refuses a fractional timeout_s",
        lambda: queue(H1, "agent.prompt",
                      {"agent": "scribe", "text": "hi", "timeout_s": 1.5}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses invalid mode",
        lambda: queue(H1, "agent.start",
                                    {"agent": "a", "harness": "claude", "mode": "daemon"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses non-string args list",
        lambda: queue(H1, "agent.start",
                                    {"agent": "a", "harness": "claude", "mode": "resident",
                                     "args": [1, 2]}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer requires option or text",
        lambda: queue(H1, "agent.answer", {"escalation_id": "esc_2"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses invalid option id chars",
        lambda: queue(H1, "agent.answer",
                                    {"escalation_id": "esc_2", "option": "Bad Option!"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses text over 2000 chars",
        lambda: queue(H1, "agent.answer",
                                    {"escalation_id": "esc_2", "text": "x" * 2001}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses escalation_id over 128 chars",
        lambda: queue(H1, "agent.answer",
                                    {"escalation_id": "e" * 129, "option": "yes"}),
        code="bad_request",
    )
    e_both = expect_host_error(
        "agent.answer refuses both option and text",
        lambda: queue(H1, "agent.answer",
                      {"escalation_id": "esc_2", "option": "yes", "text": "also"}),
        code="bad_request",
    )
    check("agent.answer both-fields message says to pass either",
          e_both is not None and "Pass either an option or --text" in str(e_both), e_both)
    c_text_only = queue(H1, "agent.answer", {"escalation_id": "esc_2", "text": "just text"})
    check("agent.answer still accepts text without an option",
          c_text_only["args"] == {"escalation_id": "esc_2", "text": "just text"},
          c_text_only)
    cancel(c_text_only["id"])

    # Valid commands across all tiers
    c_s = queue(H1, "status.get", {})
    c_w = queue(H1, "agent.wake", {"agent": "scribe"})
    c_p = queue(H1, "agent.prompt",
                              {"agent": "scribe", "text": "run tests", "timeout_s": 30})
    c_i = queue(H1, "agent.interrupt", {"agent": "scribe"})
    c_st = queue(H1, "agent.start",
                               {"agent": "worker", "harness": "claude-code",
                                "mode": "resident", "cwd": "/tmp", "args": ["--fast"]})
    c_sp = queue(H1, "agent.stop", {"agent": "worker"})
    check("all spec actions queue with expected tiers",
          (c_s["tier"], c_w["tier"], c_p["tier"], c_i["tier"], c_st["tier"], c_sp["tier"])
          == (1, 2, 2, 2, 3, 3))
    check("command records host invite token_hash",
          c_s["invite_hash"] == core._hash(t1), (c_s["invite_hash"], core._hash(t1)))
    check("get_command returns stored command with parsed args",
          hosts.get_command(c_st["id"])["args"] == {
              "agent": "worker", "harness": "claude-code", "mode": "resident",
              "cwd": "/tmp", "args": ["--fast"]})

    # --- 5. agent.prompt 8 KB UTF-8 byte cap (refused, never truncated)
    c_8k = queue(H1, "agent.prompt", {"agent": "scribe", "text": "a" * 8192})
    check("agent.prompt accepts exactly 8192 UTF-8 bytes", len(c_8k["args"]["text"]) == 8192)
    expect_host_error(
        "agent.prompt refuses 8193 ASCII bytes",
        lambda: queue(H1, "agent.prompt", {"agent": "scribe", "text": "a" * 8193}),
        code="bad_request",
    )
    # 2049 4-byte emoji = 8196 UTF-8 bytes (< 8192 chars, > 8192 bytes)
    expect_host_error(
        "agent.prompt counts UTF-8 bytes, not characters",
        lambda: queue(H1, "agent.prompt", {"agent": "scribe", "text": "\U0001f680" * 2049}),
        code="bad_request",
    )

    # --- 5b. agent / harness (80 characters) and agent.start args (1024 bytes)
    c_name = queue(H1, "agent.wake", {"agent": "é" * 80})
    check("agent of 80 characters is accepted, including non-ASCII",
          c_name["args"]["agent"] == "é" * 80)
    cancel(c_name["id"])
    expect_host_error(
        "agent of 81 characters is refused",
        lambda: queue(H1, "agent.wake", {"agent": "a" * 81}),
        code="bad_request",
    )
    started = queue(H1, "agent.start",
                    {"agent": "w", "harness": "h" * 80, "mode": "oneshot",
                     "args": ["x" * 1024] * 50})
    check("harness of 80 characters and 50 args of 1024 bytes are accepted",
          started["args"]["harness"] == "h" * 80 and len(started["args"]["args"]) == 50)
    cancel(started["id"])
    expect_host_error(
        "harness of 81 characters is refused",
        lambda: queue(H1, "agent.start",
                      {"agent": "w", "harness": "h" * 81, "mode": "oneshot"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses a 51st arg",
        lambda: queue(H1, "agent.start",
                      {"agent": "w", "harness": "claude", "mode": "oneshot",
                       "args": ["x"] * 51}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses an arg over 1024 UTF-8 bytes",
        lambda: queue(H1, "agent.start",
                      {"agent": "w", "harness": "claude", "mode": "oneshot",
                       "args": ["y" * 1025]}),
        code="bad_request",
    )

    # --- 6. Ceiling validation (1-3) and lowering rejects queued commands above it
    expect_host_error("ceiling 0 refused", lambda: ceiling(H1, 0), code="bad_request")
    expect_host_error("ceiling 4 refused", lambda: ceiling(H1, 4), code="bad_request")
    expect_host_error("ceiling bool refused", lambda: ceiling(H1, True), code="bad_request")

    c_t4 = queue(H1, "agent.answer", {"escalation_id": "esc_keep", "option": "ok"})
    lower_res = ceiling(H1, 1)
    check("lowering ceiling to 1 rejects queued tier 2 & 3 commands",
          set(lower_res["rejected_commands"]) == {c_w["id"], c_p["id"], c_i["id"], c_st["id"], c_sp["id"], c_8k["id"]},
          lower_res)
    check("tier 1 command stays queued when ceiling lowered to 1",
          hosts.get_command(c_s["id"])["state"] == "queued")
    check("tier 4 command stays queued when ceiling lowered to 1",
          hosts.get_command(c_t4["id"])["state"] == "queued")
    check("rejected command has outcome=rejected reason=ceiling_lowered",
          hosts.get_command(c_w["id"])["outcome"] == "rejected"
          and hosts.get_command(c_w["id"])["reason"] == "ceiling_lowered")
    check("lowering ceiling sends no alert",
          not any(c_w["id"] in a for a in alerts_about(c_w["id"])))
    check("host_ceiling audited with human actor_class",
          any(e["actor"] == "human" and e["actor_class"] == "human"
              and e["action"] == "host_ceiling" and e["target"] == H1
              for e in hosts.list_audit(500)))

    # --- 7. Cancel works only on queued commands
    cancelled = cancel(c_t4["id"])
    check("cancel closes queued command as rejected/cancelled",
          cancelled["state"] == "closed" and cancelled["outcome"] == "rejected"
          and cancelled["reason"] == "cancelled", cancelled)
    expect_host_error(
        "cancelling already-closed command refused",
        lambda: cancel(c_t4["id"]),
        code="bad_request",
    )
    # Mark c_s delivered directly in DB to verify delivered commands can't be cancelled
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET state='delivered', delivered_at=? WHERE id=?",
                    (core.now(), c_s["id"]))
    expect_host_error(
        "cancelling delivered command refused",
        lambda: cancel(c_s["id"]),
        code="bad_request",
    )
    expect_host_error(
        "actor without commands.issue cannot cancel a real command",
        lambda: cancel(c_s["id"], actor="agent-x"),
        code="unauthorized", status=403,
    )
    check("a capability refusal leaves the command delivered",
          hosts.get_command(c_s["id"])["state"] == "delivered")

    # --- 8. Expiry: --expires capped at TTL, and watchdog expire_commands
    c_short = queue(H1, "status.get", {}, expires_in=60)
    c_short2 = queue(H1, "status.get", {}, expires_in=30)
    c_long = queue(H1, "status.get", {}, expires_in=hosts.COMMAND_TTL_SECONDS * 10)
    dt_short = datetime.fromisoformat(c_short["expires_at"]) - datetime.fromisoformat(c_short["issued_at"])
    dt_long = datetime.fromisoformat(c_long["expires_at"]) - datetime.fromisoformat(c_long["issued_at"])
    check("shorter expires_in honored", dt_short == timedelta(seconds=60), dt_short)
    check("longer expires_in capped at COMMAND_TTL_SECONDS",
          dt_long == timedelta(seconds=hosts.COMMAND_TTL_SECONDS), dt_long)
    expect_host_error(
        "non-positive expires_in refused",
        lambda: queue(H1, "status.get", {}, expires_in=0),
        code="bad_request",
    )
    # Expire both short commands in one sweep; c_long is still in the future.
    future_ts = (datetime.fromisoformat(c_short["expires_at"]) + timedelta(seconds=1)).isoformat(timespec="seconds")
    alerts_before = len(alerts_about("expired before delivery"))
    expired = hosts.expire_commands(now_ts=future_ts)
    check("expire_commands closes overdue queued commands as expired",
          c_short["id"] in expired and c_short2["id"] in expired and c_long["id"] not in expired,
          expired)
    c_short_after = hosts.get_command(c_short["id"])
    check("expired command has state=closed outcome=expired",
          c_short_after["state"] == "closed" and c_short_after["outcome"] == "expired",
          c_short_after)
    expiry_alerts = alerts_about("expired before delivery")
    check("expiry sends one summary alert per sweep",
          len(expiry_alerts) == alerts_before + 1, expiry_alerts[-2:])
    check("expiry summary names each command and is audited per row",
          c_short["id"] in expiry_alerts[-1] and c_short2["id"] in expiry_alerts[-1]
          and sum(1 for e in hosts.list_audit(50)
                  if e["action"] == "command_expired" and e["detail"]
                  and (c_short["id"] in e["detail"] or c_short2["id"] in e["detail"])) >= 2,
          expiry_alerts[-1])
    cancel(c_long["id"])

    # --- 9. 100 queued commands per host cap
    queued_ids = [queue(H2, "status.get", {})["id"] for _ in range(100)]
    check("100 queued commands allowed for one host", len(queued_ids) == 100)
    expect_host_error(
        "101st queued command for same host refused with rate_limited (429)",
        lambda: queue(H2, "status.get", {}),
        code="rate_limited", status=429,
    )
    # Another host still has its own quota
    c_other = queue(H1, "status.get", {})
    check("100-command cap is per-host", c_other["state"] == "queued")
    cancel(c_other["id"])
    # Cancelling one on H2 frees a slot
    cancel(queued_ids[0])
    c_101 = queue(H2, "status.get", {})
    check("cancelling one queued command frees a slot", c_101["state"] == "queued")

    # --- 10. Revoke, re-invite, and forget sweeps
    # 10a. Re-invite (mark_host_invite) on H1: c_s is delivered, queue one more + open escalation
    ceiling(H1, 3)
    c_reinv = queue(H1, "agent.wake", {"agent": "scribe"})
    with hosts._con() as con:
        con.execute(
            """INSERT INTO host_escalations (
                   host, escalation_id, invite_hash, agent, kind, text, options, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (H1, "esc_reinv", core._hash(t1), "scribe", "question", "proceed?", "[]", core.now()))
    core.create_invite(H1)
    reinvited = hosts.mark_host_invite(H1)
    check("re-invite rejects queued command with invite_replaced",
          hosts.get_command(c_reinv["id"])["outcome"] == "rejected"
          and hosts.get_command(c_reinv["id"])["reason"] == "invite_replaced"
          and c_reinv["id"] in [c["id"] for c in reinvited["rejected"]])
    check("re-invite closes delivered command as failed without an alert",
          hosts.get_command(c_s["id"])["outcome"] == "failed"
          and any(c["id"] == c_s["id"] and "may have run" in c["detail"]
                  for c in reinvited["failed"])
          and not any(c_s["id"] in a for a in alerts_about(c_s["id"])))
    with hosts._con() as con:
        esc = con.execute("SELECT closed_at, close_reason FROM host_escalations "
                          "WHERE host=? AND escalation_id=?", (H1, "esc_reinv")).fetchone()
    check("re-invite closes open escalations",
          esc is not None and esc["closed_at"] is not None and esc["close_reason"] == "invite_replaced",
          dict(esc) if esc else None)
    h1_after = next(h for h in hosts.list_hosts() if h["name"] == H1)
    check("re-invite resets tier_ceiling to 1", h1_after["tier_ceiling"] == 1, h1_after["tier_ceiling"])

    # 10b. Revoke (unmark_host_invite) on H2 (which has 100 queued commands)
    ceiling(H2, 2)
    alerts_before = len(core.read_thread(hosts.ALERT_THREAD, 500))
    revoked = hosts.unmark_host_invite(H2)
    core.revoke_invite(H2)
    check("revoke closes the queue without an alert",
          len(revoked["rejected"]) == 100
          and len(core.read_thread(hosts.ALERT_THREAD, 500)) == alerts_before,
          len(revoked["rejected"]))
    check("revoke rejects all queued commands on host",
          len(hosts.list_commands(host=H2, open_only=True, limit=200)) == 0
          and hosts.get_command(c_101["id"])["outcome"] == "rejected"
          and hosts.get_command(c_101["id"])["reason"] == "invite_revoked")
    h2_after = next(h for h in hosts.list_hosts() if h["name"] == H2)
    check("revoke resets tier_ceiling to 1", h2_after["tier_ceiling"] == 1, h2_after["tier_ceiling"])
    expect_host_error(
        "queuing on revoked host refused",
        lambda: queue(H2, "status.get", {}),
        code="unauthorized", status=403,
    )

    # 10c. Forget host on H3
    ceiling(H3, 2)
    c_fgt = queue(H3, "agent.wake", {"agent": "scribe"})
    forgotten = hosts.forget_host(H3)
    check("forget_host rejects queued commands with host_forgotten and no alert",
          forgotten["forgotten"]
          and c_fgt["id"] in [c["id"] for c in forgotten["rejected"]]
          and hosts.get_command(c_fgt["id"])["reason"] == "host_forgotten"
          and not any(c_fgt["id"] in a for a in alerts_about(c_fgt["id"])))

    # --- 11. CLI commands (host-ceiling, command, commands, cancel, warning on never-fetched)
    r = cli("host-ceiling", H1, "2")
    check("CLI host-ceiling succeeds", r.returncode == 0 and "tier ceiling to 2" in r.stdout,
          (r.returncode, r.stdout, r.stderr))
    r = cli("host-ceiling", H1, "9")
    check("CLI host-ceiling rejects out-of-range ceiling", r.returncode != 0, (r.returncode, r.stderr))
    r = cli("command", H1, "agent.prompt", "--agent", "scribe", "--text", "hello", "--expires", "5m")
    check("CLI command queues and warns when host never called host_fetch",
          r.returncode == 0 and "Queued cmd_" in r.stdout and "never called host_fetch" in r.stderr,
          (r.returncode, r.stdout, r.stderr))
    cli_cmd_id = r.stdout.split()[1]
    r = cli("commands", "--host", H1, "--open")
    check("CLI commands --host --open lists queued command",
          r.returncode == 0 and cli_cmd_id in r.stdout, (r.returncode, r.stdout))
    r = cli("commands", cli_cmd_id)
    check("CLI commands <id> shows command JSON",
          r.returncode == 0 and json.loads(r.stdout)["id"] == cli_cmd_id, (r.returncode, r.stdout))
    r = cli("hosts")
    check("CLI hosts shows queued count",
          r.returncode == 0 and "queued 1" in r.stdout, (r.returncode, r.stdout))
    r = cli("cancel", cli_cmd_id)
    check("CLI cancel cancels queued command",
          r.returncode == 0 and f"Cancelled {cli_cmd_id}" in r.stdout, (r.returncode, r.stdout))
    r = cli("cancel", cli_cmd_id)
    check("CLI cancel fails on already-cancelled command", r.returncode != 0, (r.returncode, r.stderr))
    r = cli("host-ceiling", H1, "2")
    r = cli("command", H1, "agent.wake", "--agent", "scribe")
    low_id = r.stdout.split()[1]
    r = cli("host-ceiling", H1, "1")
    check("CLI host-ceiling lowering prints each closed command (id, action, agent)",
          r.returncode == 0 and f"{low_id}  agent.wake  scribe" in r.stdout
          and "[alert" not in r.stdout and "[alert" not in r.stderr,
          (r.returncode, r.stdout, r.stderr))
    check("CLI host-ceiling lowering sends no alert",
          not any(low_id in a for a in alerts_about(low_id)))

    r = cli("host-ceiling", H1, "2")
    r = cli("command", H1, "agent.wake", "--agent", "scribe")
    inv_id = r.stdout.split()[1]
    r = cli("invite", H1, "--host")
    check("CLI re-invite prints the queued command it closed",
          r.returncode == 0 and inv_id in r.stdout and "agent.wake" in r.stdout
          and "scribe" in r.stdout and "[alert" not in r.stdout,
          (r.returncode, r.stdout, r.stderr))
    check("CLI re-invite sends no alert", not any(inv_id in a for a in alerts_about(inv_id)))

    r = cli("host-ceiling", H1, "2")
    r = cli("command", H1, "agent.wake", "--agent", "scribe")
    rev_q = r.stdout.split()[1]
    r = cli("command", H1, "status.get")
    rev_d = r.stdout.split()[1]
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET state='delivered', delivered_at=? WHERE id=?",
                    (core.now(), rev_d))
    r = cli("revoke", H1)
    check("CLI revoke prints closed commands, including that a delivered action may have run",
          r.returncode == 0 and rev_q in r.stdout and rev_d in r.stdout
          and "the action may have run" in r.stdout
          and "[alert" not in r.stdout and "[alert" not in r.stderr,
          (r.returncode, r.stdout, r.stderr))
    check("CLI revoke sends no alert",
          not any(rev_q in a or rev_d in a for a in alerts_about(H1)))

    hf = f"cmd-hf-{RUN}"
    setup_host(hf, ["agent.wake"])
    ceiling(hf, 2)
    c_hf = queue(hf, "agent.wake", {"agent": "scribe"})
    r = cli("forget-host", hf)
    check("CLI forget-host prints the queued command it closed",
          r.returncode == 0 and c_hf["id"] in r.stdout and "agent.wake" in r.stdout
          and "scribe" in r.stdout and "[alert" not in r.stdout,
          (r.returncode, r.stdout, r.stderr))
    check("CLI forget-host sends no alert",
          not any(c_hf["id"] in a for a in alerts_about(c_hf["id"])))

    ghost = f"cmd-ghost-{RUN}"
    setup_host(ghost, ["status.get"])
    c_ghost = queue(ghost, "status.get", {})
    with hosts._con() as con:
        con.execute("DELETE FROM hosts WHERE name=?", (ghost,))
        con.execute("DELETE FROM host_invites WHERE name=?", (ghost,))
    r = cli("forget-host", ghost)
    check("CLI forget-host prints closures even when the host row is already gone",
          r.returncode == 0 and "No host named" in r.stdout and c_ghost["id"] in r.stdout
          and hosts.get_command(c_ghost["id"])["reason"] == "host_forgotten",
          (r.returncode, r.stdout, r.stderr))

    # --- 12. No per-connection write on _con() / expire_commands() when nothing is due,
    #         and named-column INSERT safety (dummy column on host_commands)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        iso_db = Path(tmp) / "iso.db"
        orig_db = core.DB_PATH
        try:
            core.DB_PATH = iso_db
            setup_host("iso-host", ["status.get"])
            observer = sqlite3.connect(iso_db)
            v_before = observer.execute("PRAGMA data_version").fetchone()[0]
            with hosts._con() as con:
                con.execute("SELECT COUNT(*) FROM host_commands").fetchone()
            hosts.expire_commands()
            hosts.check_overdue_commands()
            v_after = observer.execute("PRAGMA data_version").fetchone()[0]
            observer.close()
            check("opening _con(), expire_commands() and check_overdue_commands() with nothing due perform zero writes",
                  v_before == v_after, (v_before, v_after))

            # Sabotage check: adding a dummy column must not break named-column INSERTs
            with hosts._con() as con:
                con.execute("ALTER TABLE host_commands ADD COLUMN dummy_extra TEXT")
            c_dummy = queue("iso-host", "status.get", {})
            check("queue_command uses named columns (survives extra column on host_commands)",
                  c_dummy["state"] == "queued")
        finally:
            core.DB_PATH = orig_db

    # --- 13. host_register advertises fetch_max_seconds on v1 only; REST /api & MCP expose fetch/result
    HF = f"cmd-hf-{RUN}"
    HF2 = f"cmd-hf2-{RUN}"
    HF_UNREG = f"cmd-unreg-{RUN}"
    AGENT_CALLER = f"cmd-ag-{RUN}"

    tf = core.create_invite(HF)
    hosts.mark_host_invite(HF)
    tf2 = core.create_invite(HF2)
    hosts.mark_host_invite(HF2)
    t_unreg = core.create_invite(HF_UNREG)
    hosts.mark_host_invite(HF_UNREG)
    t_agent = core.create_invite(AGENT_CALLER)

    code, reg_v1 = http_post(f"/a/{tf}/api/host_register", {
        "v": 1, "name": HF, "os": "linux", "host_agent": "0.3.0",
        "drivers": ["herdr"], "actions": ALL_ACTIONS,
    })
    fetch_max = reg_v1.get("fetch_max_seconds") if isinstance(reg_v1, dict) else None
    check("v1 host_register includes fetch_max_seconds",
          code == 200 and isinstance(fetch_max, int) and fetch_max == hosts.FETCH_MAX_SECONDS,
          (code, reg_v1))

    code, reg_v0 = http_post(f"/a/{tf2}/api/host_register", {
        "v": 0, "platform": "linux", "agent_version": "0.0.1",
    })
    check("v0 host_register omits fetch_max_seconds",
          code == 200 and "fetch_max_seconds" not in reg_v0, (code, reg_v0))

    # Re-register HF2 as v1 for later tests
    code, _ = http_post(f"/a/{tf2}/api/host_register", {
        "v": 1, "name": HF2, "os": "linux", "host_agent": "0.3.0",
        "drivers": ["herdr"], "actions": ALL_ACTIONS,
    })
    check("HF2 v1 register succeeds", code == 200, code)

    code, api_info2 = http_get(f"/a/{tf}/api")
    rest_tools2 = set((api_info2 or {}).get("tools", {}))
    check("GET /api exposes host_fetch and host_result",
          {"host_fetch", "host_result"} <= rest_tools2, rest_tools2)

    # --- 14. Auth, versioning, unknown fields, and unregistered host on host_fetch & host_result
    code, r = http_post("/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("REST host_fetch without invite refused with 401 unauthorized",
          code == 401 and r["error"]["code"] == "unauthorized", (code, r))
    code, r = http_post("/api/host_result", {"v": 1, "id": "cmd_x", "outcome": "applied"})
    check("REST host_result without invite refused with 401 unauthorized",
          code == 401 and r["error"]["code"] == "unauthorized", (code, r))

    bogus_hdr = {"Authorization": f"Bearer bogus-step4-{RUN}"}
    code, r = http_post("/api/host_fetch", {"v": 1, "wait_seconds": 0}, headers=bogus_hdr)
    check("REST host_fetch with bogus Bearer token refused with 401",
          code == 401 and r["error"]["code"] == "unauthorized", (code, r))

    code, r = http_post(f"/a/{t_agent}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("REST host_fetch with agent invite refused with 403 unauthorized",
          code == 403 and r["error"]["code"] == "unauthorized", (code, r))
    code, r = http_post(f"/a/{t_agent}/api/host_result",
                        {"v": 1, "id": "cmd_x", "outcome": "applied"})
    check("REST host_result with agent invite refused with 403 unauthorized",
          code == 403 and r["error"]["code"] == "unauthorized", (code, r))

    # v0 calls get unsupported_version in v0's flat string error shape
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 0, "wait_seconds": 0})
    check("v0 host_fetch gets 400 flat string unsupported_version",
          code == 400 and isinstance(r.get("error"), str)
          and "unsupported_version" in r["error"], (code, r))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"wait_seconds": 0})
    check("omitted-v host_fetch gets 400 flat string unsupported_version",
          code == 400 and isinstance(r.get("error"), str)
          and "unsupported_version" in r["error"], (code, r))
    code, r = http_post(f"/a/{tf}/api/host_result",
                        {"v": 0, "id": "cmd_x", "outcome": "applied"})
    check("v0 host_result gets 400 flat string unsupported_version",
          code == 400 and isinstance(r.get("error"), str)
          and "unsupported_version" in r["error"], (code, r))

    # Unknown version gets structured unsupported_version with versions list
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 99, "wait_seconds": 0})
    check("v=99 host_fetch gets structured unsupported_version with versions",
          code == 400 and isinstance(r.get("error"), dict)
          and r["error"]["code"] == "unsupported_version"
          and r["error"]["versions"] == [0, 1], (code, r))

    # Unregistered host invite gets unknown_host
    code, r = http_post(f"/a/{t_unreg}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("unregistered host_fetch gets 400 unknown_host",
          code == 400 and r["error"]["code"] == "unknown_host", (code, r))

    # Negative wait_seconds returns immediately (like 0)
    t0 = time.monotonic()
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": -1})
    dt_neg = time.monotonic() - t0
    check("negative wait_seconds returns immediately with empty list",
          code == 200 and r == {"v": 1, "commands": []} and dt_neg < 0.5,
          (code, r, round(dt_neg, 2)))

    # Invalid wait_seconds (bool, non-numeric, non-finite) refused
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": True})
    check("bool wait_seconds refused with bad_request",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": "fast"})
    check("non-numeric wait_seconds refused with bad_request",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        try:
            await hosts.host_fetch(HF, wait_seconds=bad_val, v=1)
            check(f"non-finite wait_seconds ({bad_val}) refused with bad_request", False, "succeeded")
        except hosts.HostError as e:
            check(f"non-finite wait_seconds ({bad_val}) refused with bad_request",
                  e.code == "bad_request", (e.code, str(e)))

    # Unknown fields ignored on REST host_fetch (also sets last_fetch_at)
    code, r = http_post(f"/a/{tf}/api/host_fetch",
                        {"v": 1, "wait_seconds": 0, "future_field": "ignored"})
    check("host_fetch ignores unknown fields and returns empty commands list",
          code == 200 and r == {"v": 1, "commands": []}, (code, r))
    hf_row = next(h for h in hosts.list_hosts() if h["name"] == HF)
    check("host_fetch sets hosts.last_fetch_at", hf_row.get("last_fetch_at") is not None, hf_row)

    # CLI relay command no longer warns after host has called host_fetch
    r_cli = cli("command", HF, "status.get")
    check("CLI relay command does not warn after host has fetched",
          r_cli.returncode == 0 and "never called host_fetch" not in r_cli.stderr,
          (r_cli.returncode, r_cli.stdout, r_cli.stderr))
    # Drain that queued status.get
    code, drain = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("drain single command from HF", code == 200 and len(drain["commands"]) == 1, (code, drain))

    # --- 15. Issue order, at-most-once delivery, and concurrent fetches get disjoint sets
    ceiling(HF, 2)
    c_ord1 = queue(HF, "status.get", {})
    c_ord2 = queue(HF, "agent.wake", {"agent": "scribe"})
    c_ord3 = queue(HF, "agent.prompt", {"agent": "scribe", "text": "check in"})

    code, r = http_post("/api/host_fetch", {"v": 1, "wait_seconds": 0},
                        headers={"Authorization": f"Bearer {tf}"})
    cmds = r.get("commands", []) if isinstance(r, dict) else []
    check("host_fetch over Bearer delivers commands in issue order",
          code == 200 and [c["id"] for c in cmds] == [c_ord1["id"], c_ord2["id"], c_ord3["id"]],
          (code, r))
    env0 = cmds[0]
    check("command envelope has all spec section 5 fields",
          set(env0.keys()) == {"v", "id", "action", "args", "tier", "issued_by", "ts", "expires_at"}
          and env0["v"] == 1 and env0["action"] == "status.get"
          and env0["tier"] == 1 and env0["issued_by"] == "human", env0)
    # Second fetch gets nothing (at most once)
    code, r2 = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("at-most-once: second fetch returns empty list",
          code == 200 and r2 == {"v": 1, "commands": []}, (code, r2))

    # Concurrent fetches get disjoint sets
    conc_ids = [queue(HF, "status.get", {})["id"] for _ in range(6)]
    res_a, res_b = await asyncio.gather(
        asyncio.to_thread(http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0}),
        asyncio.to_thread(http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0}),
    )
    ids_a = [c["id"] for c in res_a[1].get("commands", [])]
    ids_b = [c["id"] for c in res_b[1].get("commands", [])]
    check("two concurrent fetches get disjoint sets covering all queued commands once",
          res_a[0] == 200 and res_b[0] == 200
          and set(ids_a).isdisjoint(set(ids_b))
          and sorted(ids_a + ids_b) == sorted(conc_ids),
          (ids_a, ids_b, conc_ids))

    # --- 16. Long poll: early return on mid-wait command, timeout returns [], wait_seconds capped
    t0 = time.monotonic()
    async def queue_delayed():
        await asyncio.sleep(0.35)
        return queue(HF, "status.get", {})

    fetch_task = asyncio.create_task(
        asyncio.to_thread(http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 5})
    )
    q_mid = await queue_delayed()
    code_mid, r_mid = await fetch_task
    dt_mid = time.monotonic() - t0
    # One poll is FETCH_POLL_INTERVAL (1s). The bound stays under the 5s wait so a
    # fetch that never wakes still fails, with room for a slow Windows runner.
    check("long poll returns early when command arrives mid-wait",
          code_mid == 200 and [c["id"] for c in r_mid["commands"]] == [q_mid["id"]]
          and hosts.FETCH_POLL_INTERVAL == 1.0
          and dt_mid < 4.0,
          (code_mid, r_mid, round(dt_mid, 2), hosts.FETCH_POLL_INTERVAL))

    t0 = time.monotonic()
    code_to, r_to = await asyncio.to_thread(
        http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0.4}
    )
    dt_to = time.monotonic() - t0
    check("long poll returns [] on timeout",
          code_to == 200 and r_to == {"v": 1, "commands": []} and 0.3 <= dt_to < 2.5,
          (code_to, r_to, round(dt_to, 2)))

    if fetch_max is not None and fetch_max <= 5:
        t0 = time.monotonic()
        code_cap, r_cap = await asyncio.to_thread(
            http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": fetch_max + 60}
        )
        dt_cap = time.monotonic() - t0
        check("wait_seconds is capped at fetch_max_seconds",
              code_cap == 200 and r_cap == {"v": 1, "commands": []}
              and (fetch_max - 0.3) <= dt_cap < (fetch_max + 3.0),
              (code_cap, r_cap, round(dt_cap, 2), fetch_max))

        # Omitting wait_seconds long-polls up to fetch_max_seconds
        t0 = time.monotonic()
        code_def, r_def = await asyncio.to_thread(
            http_post, f"/a/{tf}/api/host_fetch", {"v": 1}
        )
        dt_def = time.monotonic() - t0
        check("omitted wait_seconds long-polls up to fetch_max_seconds",
              code_def == 200 and r_def == {"v": 1, "commands": []}
              and (fetch_max - 0.3) <= dt_def < (fetch_max + 3.0),
              (code_def, r_def, round(dt_def, 2), fetch_max))

    # 16b. Re-invite mid-wait: the old secret's fetch ends and gets none of the
    # new invite's commands.
    HR = f"cmd-hr-{RUN}"
    tr = core.create_invite(HR)
    hosts.mark_host_invite(HR)
    code, _ = http_post(f"/a/{tr}/api/host_register", {
        "v": 1, "name": HR, "os": "linux", "host_agent": "0.3.0",
        "drivers": ["herdr"], "actions": ALL_ACTIONS})
    old_fetch = asyncio.create_task(
        asyncio.to_thread(http_post, f"/a/{tr}/api/host_fetch", {"v": 1, "wait_seconds": 5}))
    await asyncio.sleep(0.35)
    core.create_invite(HR)
    hosts.mark_host_invite(HR)
    c_new = queue(HR, "status.get", {})
    code_old, r_old = await old_fetch
    check("re-invite mid-wait: old secret's fetch is refused and gets no new commands",
          code_old == 401 and hosts.get_command(c_new["id"])["state"] == "queued",
          (code_old, r_old, hosts.get_command(c_new["id"])["state"]))

    # --- 17. Re-checks at fetch: expiry, invite_hash, ceiling, advertised actions
    # 17a. Expired command is closed as expired, never delivered
    c_exp_f = queue(HF, "status.get", {})
    past_ts = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(timespec="seconds")
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET expires_at=? WHERE id=?", (past_ts, c_exp_f["id"]))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("expired command never delivered at fetch and closed as expired",
          code == 200 and r["commands"] == []
          and hosts.get_command(c_exp_f["id"])["outcome"] == "expired",
          (code, r, hosts.get_command(c_exp_f["id"])))

    # 17b. Invite hash mismatch is rejected, never delivered
    c_inv_f = queue(HF, "status.get", {})
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET invite_hash='stale-hash' WHERE id=?",
                    (c_inv_f["id"],))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("invite_hash mismatch rejected at fetch as invite_replaced and never delivered",
          code == 200 and r["commands"] == []
          and hosts.get_command(c_inv_f["id"])["outcome"] == "rejected"
          and hosts.get_command(c_inv_f["id"])["reason"] == "invite_replaced"
          and any("invite_replaced" in m for m in alerts_about(c_inv_f["id"]))
          and not any("invite_mismatch" in m for m in alerts_about(c_inv_f["id"])),
          (code, r, hosts.get_command(c_inv_f["id"]), alerts_about(c_inv_f["id"])))

    # 17c. Ceiling lowered (even if queued row remained) -> rejected at fetch; tier 4 still delivers
    ceiling(HF, 2)
    c_ceil_f = queue(HF, "agent.wake", {"agent": "scribe"})
    c_t4_f = queue(HF, "agent.answer", {"escalation_id": "esc_f1", "option": "yes"})
    with hosts._con() as con:
        con.execute("UPDATE hosts SET tier_ceiling=1 WHERE name=?", (HF,))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("fetch re-checks ceiling (rejects tier 2 at ceiling 1, still delivers tier 4)",
          code == 200 and [c["id"] for c in r["commands"]] == [c_t4_f["id"]]
          and hosts.get_command(c_ceil_f["id"])["outcome"] == "rejected"
          and hosts.get_command(c_ceil_f["id"])["reason"] == "ceiling_lowered",
          (code, r, hosts.get_command(c_ceil_f["id"])))

    # 17d. Host re-registers without action -> unsupported at fetch
    ceiling(HF, 2)
    c_unsup_f = queue(HF, "agent.wake", {"agent": "scribe"})
    http_post(f"/a/{tf}/api/host_register", {
        "v": 1, "name": HF, "os": "linux", "host_agent": "0.3.0",
        "drivers": ["herdr"], "actions": ["status.get"],
    })
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("re-registering without action closes queued command as unsupported at fetch",
          code == 200 and r["commands"] == []
          and hosts.get_command(c_unsup_f["id"])["outcome"] == "unsupported",
          (code, r, hosts.get_command(c_unsup_f["id"])))
    # Restore actions on HF
    http_post(f"/a/{tf}/api/host_register", {
        "v": 1, "name": HF, "os": "linux", "host_agent": "0.3.0",
        "drivers": ["herdr"], "actions": ALL_ACTIONS,
    })

    # 17e. Several fetch-time closures share one summary alert
    c_f1 = queue(HF, "status.get", {})
    c_f2 = queue(HF, "status.get", {})
    past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds")
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET expires_at=? WHERE id IN (?, ?)",
                    (past, c_f1["id"], c_f2["id"]))
    before_fetch = len(alerts_about("at fetch"))
    code, r = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    fetch_alerts = alerts_about("at fetch")
    check("one fetch closes two expired commands with a single summary",
          code == 200 and r.get("commands") == []
          and len(fetch_alerts) == before_fetch + 1
          and c_f1["id"] in fetch_alerts[-1] and c_f2["id"] in fetch_alerts[-1]
          and hosts.get_command(c_f1["id"])["outcome"] == "expired"
          and hosts.get_command(c_f2["id"])["outcome"] == "expired",
          (code, r, fetch_alerts[-1:] if fetch_alerts else None))

    # 17f. That summary is committed with the batch, before the long poll returns
    c_w1 = queue(HF, "status.get", {})
    c_w2 = queue(HF, "status.get", {})
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET expires_at=? WHERE id IN (?, ?)",
                    (past, c_w1["id"], c_w2["id"]))
    before_wait = len(alerts_about("at fetch"))
    wait_fetch = asyncio.create_task(
        asyncio.to_thread(http_post, f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 5}))
    await asyncio.sleep(0.4)
    early_alerts = alerts_about("at fetch")
    check("fetch summary is committed before the long poll returns",
          not wait_fetch.done()
          and len(early_alerts) == before_wait + 1
          and c_w1["id"] in early_alerts[-1] and c_w2["id"] in early_alerts[-1],
          (wait_fetch.done(), early_alerts[-1:] if early_alerts else None))
    live = queue(HF, "status.get", {})
    code, r = await wait_fetch
    check("long poll still delivers a command queued after that summary",
          code == 200 and [c["id"] for c in r.get("commands", [])] == [live["id"]],
          (code, r))

    # --- 18. host_result: all outcomes, idempotency, unknown fields, and bad_request errors
    for out_val in hosts.COMMAND_OUTCOMES:
        c_o = queue(HF, "status.get", {})
        http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
        code, rr = http_post(f"/a/{tf}/api/host_result", {
            "v": 1, "id": c_o["id"], "outcome": out_val,
            "reason": "r" if out_val == "rejected" else "",
            "detail": "d" if out_val == "failed" else "",
            "extra_ignored": 123,
        })
        stored = hosts.get_command(c_o["id"])
        check(f"host_result accepts outcome={out_val!r}",
              code == 200 and rr == {"v": 1, "ok": True, "id": c_o["id"], "outcome": out_val}
              and stored["state"] == "closed" and stored["outcome"] == out_val,
              (code, rr, stored))

    # Idempotency: duplicate host_result with different outcome is a no-op and echoes stored
    c_idem = queue(HF, "status.get", {})
    http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    code1, rr1 = http_post(f"/a/{tf}/api/host_result", {
        "v": 1, "id": c_idem["id"], "outcome": "applied", "detail": "done",
    })
    code2, rr2 = http_post(f"/a/{tf}/api/host_result", {
        "v": 1, "id": c_idem["id"], "outcome": "failed", "detail": "late overwrite attempt",
    })
    stored_idem = hosts.get_command(c_idem["id"])
    check("duplicate host_result is idempotent and does not overwrite stored outcome",
          code1 == 200 and code2 == 200 and rr2["outcome"] == "applied"
          and stored_idem["outcome"] == "applied" and stored_idem["detail"] == "done",
          (code1, rr1, code2, rr2, stored_idem))

    # reason 200 / detail 2000 are Unicode characters (Python len), and longer is cut.
    c_cut = queue(HF, "status.get", {})
    http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    code, rr = http_post(f"/a/{tf}/api/host_result", {
        "v": 1, "id": c_cut["id"], "outcome": "failed",
        "reason": "é" * 201, "detail": "é" * 2001,
    })
    stored_cut = hosts.get_command(c_cut["id"])
    check("host_result cuts reason to 200 characters and detail to 2000",
          code == 200 and stored_cut["reason"] == "é" * 200
          and stored_cut["detail"] == "é" * 2000
          and len(stored_cut["reason"]) == 200 and len(stored_cut["detail"]) == 2000,
          (code, rr, None if stored_cut["reason"] is None else len(stored_cut["reason"]),
           None if stored_cut["detail"] is None else len(stored_cut["detail"])))

    # Refused with bad_request: unknown id, another host's id, undelivered, never-delivered closed, bad outcome
    code, rr = http_post(f"/a/{tf}/api/host_result",
                         {"v": 1, "id": "cmd_does_not_exist", "outcome": "applied"})
    check("host_result unknown id -> 400 bad_request",
          code == 400 and rr["error"]["code"] == "bad_request", (code, rr))

    c_hf2 = queue(HF2, "status.get", {})
    http_post(f"/a/{tf2}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    code, rr = http_post(f"/a/{tf}/api/host_result",
                         {"v": 1, "id": c_hf2["id"], "outcome": "applied"})
    check("host_result for another host's command -> 400 bad_request",
          code == 400 and rr["error"]["code"] == "bad_request", (code, rr))

    c_undel = queue(HF, "status.get", {})
    code, rr = http_post(f"/a/{tf}/api/host_result",
                         {"v": 1, "id": c_undel["id"], "outcome": "applied"})
    check("host_result for queued (undelivered) command -> 400 bad_request",
          code == 400 and rr["error"]["code"] == "bad_request", (code, rr))
    cancel(c_undel["id"])
    code, rr = http_post(f"/a/{tf}/api/host_result",
                         {"v": 1, "id": c_undel["id"], "outcome": "applied"})
    check("host_result for cancelled (never-delivered) command -> 400 bad_request",
          code == 400 and rr["error"]["code"] == "bad_request", (code, rr))

    code, rr = http_post(f"/a/{tf2}/api/host_result",
                         {"v": 1, "id": c_hf2["id"], "outcome": "made_up"})
    check("host_result bad outcome -> 400 bad_request",
          code == 400 and rr["error"]["code"] == "bad_request", (code, rr))

    # --- 19. Overdue-result alert fires once; late host_result still accepted; MCP round-trip; revoked invite
    # Overdue-result alert on c_hf2 (still delivered)
    overdue_ts = (datetime.now(timezone.utc)
                  + timedelta(seconds=hosts.COMMAND_RESULT_ALERT_SECONDS + 10)).isoformat(
        timespec="seconds")
    alerted1 = hosts.check_overdue_commands(now_ts=overdue_ts)
    check("check_overdue_commands alerts once for delivered command past threshold",
          c_hf2["id"] in alerted1
          and hosts.get_command(c_hf2["id"])["overdue_alerted_at"] is not None
          and hosts.get_command(c_hf2["id"])["state"] == "delivered"
          and any("no result yet" in m for m in alerts_about(c_hf2["id"])),
          (alerted1, hosts.get_command(c_hf2["id"])))
    alerted2 = hosts.check_overdue_commands(now_ts=overdue_ts)
    check("check_overdue_commands does not re-alert",
          c_hf2["id"] not in alerted2, alerted2)
    code, rr = http_post(f"/a/{tf2}/api/host_result",
                         {"v": 1, "id": c_hf2["id"], "outcome": "applied"})
    check("late host_result after overdue alert is still accepted",
          code == 200 and rr["outcome"] == "applied"
          and hosts.get_command(c_hf2["id"])["state"] == "closed",
          (code, rr, hosts.get_command(c_hf2["id"])))

    # Two delivered commands share one summary; each is marked once and stays delivered.
    c_od_a = queue(HF, "status.get", {})
    c_od_b = queue(HF, "status.get", {})
    code, fetched_od = http_post(f"/a/{tf}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    got_od = {c["id"] for c in fetched_od.get("commands", [])}
    check("both commands for the overdue summary were delivered",
          code == 200 and {c_od_a["id"], c_od_b["id"]} <= got_od, (code, fetched_od))
    before_od = alerts_about("no result yet")
    alerted_pair = hosts.check_overdue_commands(now_ts=overdue_ts)
    new_od = [m for m in alerts_about("no result yet") if m not in before_od]
    row_a, row_b = hosts.get_command(c_od_a["id"]), hosts.get_command(c_od_b["id"])
    check("one overdue sweep sends one summary for two commands",
          c_od_a["id"] in alerted_pair and c_od_b["id"] in alerted_pair
          and len(new_od) == 1
          and c_od_a["id"] in new_od[0] and c_od_b["id"] in new_od[0]
          and row_a["state"] == "delivered" and row_b["state"] == "delivered"
          and row_a["overdue_alerted_at"] is not None
          and row_b["overdue_alerted_at"] is not None,
          (alerted_pair, new_od, row_a, row_b))
    overdue_audits = [
        e for e in hosts.list_audit(300)
        if e["action"] == "command_result_overdue" and e["actor"] == "hub"
        and (c_od_a["id"] in (e["detail"] or "") or c_od_b["id"] in (e["detail"] or ""))
    ]
    check("overdue summary still audits each command once",
          len(overdue_audits) == 2, overdue_audits)
    again_od = hosts.check_overdue_commands(now_ts=overdue_ts)
    check("overdue sweep does not repeat commands it already summarized",
          c_od_a["id"] not in again_od and c_od_b["id"] not in again_od
          and len(alerts_about("no result yet")) == len(before_od) + 1,
          (again_od, len(alerts_about("no result yet")), len(before_od)))
    code, rr = http_post(f"/a/{tf}/api/host_result",
                         {"v": 1, "id": c_od_a["id"], "outcome": "applied"})
    check("late host_result is accepted for a command inside an overdue summary",
          code == 200 and rr["outcome"] == "applied"
          and hosts.get_command(c_od_a["id"])["state"] == "closed",
          (code, rr, hosts.get_command(c_od_a["id"])))

    # MCP round-trip for host_fetch and host_result (plus v0 & agent invite over MCP)
    c_mcp = queue(HF, "status.get", {})
    async with Client(f"{BASE}/a/{tf}/mcp") as c:
        r_v0_mcp = mcp_data(await c.call_tool("host_fetch", {"v": 0, "wait_seconds": 0}))
        check("MCP v0 host_fetch gets flat unsupported_version",
              isinstance(r_v0_mcp.get("error"), str)
              and "unsupported_version" in r_v0_mcp["error"], r_v0_mcp)
        r_fetch_mcp = mcp_data(await c.call_tool("host_fetch", {"v": 1, "wait_seconds": 0}))
        check("MCP host_fetch delivers queued command",
              r_fetch_mcp.get("v") == 1
              and [x["id"] for x in r_fetch_mcp.get("commands", [])] == [c_mcp["id"]],
              r_fetch_mcp)
        r_res_mcp = mcp_data(await c.call_tool("host_result", {
            "v": 1, "id": c_mcp["id"], "outcome": "applied",
        }))
        check("MCP host_result records outcome",
              r_res_mcp == {"v": 1, "ok": True, "id": c_mcp["id"], "outcome": "applied"},
              r_res_mcp)

    async with Client(f"{BASE}/a/{t_agent}/mcp") as c:
        r_ag_mcp = mcp_data(await c.call_tool("host_fetch", {"v": 1, "wait_seconds": 0}))
        check("MCP host_fetch with agent invite refused as unauthorized",
              isinstance(r_ag_mcp.get("error"), dict)
              and r_ag_mcp["error"]["code"] == "unauthorized", r_ag_mcp)

    # Revoked host invite gets 401 on host_fetch and host_result
    hosts.unmark_host_invite(HF2)
    core.revoke_invite(HF2)
    code, rr = http_post(f"/a/{tf2}/api/host_fetch", {"v": 1, "wait_seconds": 0})
    check("revoked host invite gets 401 on host_fetch",
          code == 401 and rr["error"]["code"] == "unauthorized", (code, rr))
    code, rr = http_post(f"/a/{tf2}/api/host_result",
                         {"v": 1, "id": c_hf2["id"], "outcome": "applied"})
    check("revoked host invite gets 401 on host_result",
          code == 401 and rr["error"]["code"] == "unauthorized", (code, rr))

    # Audit trail check for deliver, result, and overdue
    aud = hosts.list_audit(500)
    aud_actions = {(e["action"], e["actor_class"]) for e in aud}
    check("audit log records command_delivered, command_result, and command_result_overdue",
          ("command_delivered", "host") in aud_actions
          and ("command_result", "host") in aud_actions
          and ("command_result_overdue", "hub") in aud_actions,
          aud_actions)

    # --- 20. Sweeps close commands a schema-2 hub orphaned, and do not alert.
    # Schema-2 forget_host deletes the hosts row and revokes the invite only when
    # host_invites was still present, so the invite (and its hash) can outlive the
    # host. Rows are planted directly: the current revoke and forget paths already
    # sweep, and these leftovers are what that older hub leaves behind.
    orphan_hosts = {
        "invite": f"cmd-or-inv-{RUN}",   # hosts row kept, invite deleted
        "hash": f"cmd-or-hash-{RUN}",    # hosts row and invite kept, hash stale
        "host": f"cmd-or-host-{RUN}",    # hosts row deleted, invite still matches
        "both": f"cmd-or-both-{RUN}",    # hosts row and invite both gone
        "live": f"cmd-or-live-{RUN}",    # current invite; existing behavior
    }
    for name in orphan_hosts.values():
        setup_host(name, ["status.get"])
    queued = {k: queue(name, "status.get", {}) for k, name in orphan_hosts.items()}
    delivered = {k: queue(name, "status.get", {}) for k, name in orphan_hosts.items()}
    kept = queue(orphan_hosts["live"], "status.get", {})
    delivered_at = core.now()
    with hosts._con() as con:
        for cmd in delivered.values():
            con.execute(
                "UPDATE host_commands SET state='delivered', delivered_at=? WHERE id=?",
                (delivered_at, cmd["id"]))
        con.execute("UPDATE host_commands SET invite_hash=? WHERE host=?",
                    ("stale-hash", orphan_hosts["hash"]))
        con.execute("DELETE FROM hosts WHERE name=?", (orphan_hosts["host"],))
        con.execute("DELETE FROM hosts WHERE name=?", (orphan_hosts["both"],))
    core.revoke_invite(orphan_hosts["invite"])
    core.revoke_invite(orphan_hosts["both"])
    sweep_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(
        seconds=hosts.COMMAND_TTL_SECONDS + hosts.COMMAND_RESULT_ALERT_SECONDS + 60)
    sweep_ts = sweep_at.isoformat(timespec="seconds")
    with hosts._con() as con:
        con.execute(
            "UPDATE host_commands SET expires_at=? WHERE id=?",
            ((sweep_at + timedelta(days=1)).isoformat(timespec="seconds"), kept["id"]))

    def hub_audit(action, cmd_id, fragment):
        return any(
            e["action"] == action and e["actor"] == "hub" and cmd_id in (e["detail"] or "")
            and fragment in (e["detail"] or "")
            for e in hosts.list_audit(1000))

    expired_ids = hosts.expire_commands(now_ts=sweep_ts)
    quiet = (
        ("invite", "invite_revoked", "missing invite"),
        ("hash", "invite_replaced", "stale invite hash"),
        ("host", "host_forgotten", "missing hosts row"),
        ("both", "host_forgotten", "missing hosts row and invite"),
    )
    for key, reason, label in quiet:
        row = hosts.get_command(queued[key]["id"])
        check(f"expire_commands closes a queued command ({label}) as {reason} with no alert",
              row["state"] == "closed" and row["outcome"] == "rejected" and row["reason"] == reason
              and queued[key]["id"] not in expired_ids and not alerts_about(queued[key]["id"])
              and hub_audit("command_rejected", queued[key]["id"], f"reason={reason}"),
              (expired_ids, row, alerts_about(queued[key]["id"])))
    live_q = hosts.get_command(queued["live"]["id"])
    check("expire_commands still alerts a queued command on the current invite",
          queued["live"]["id"] in expired_ids
          and live_q["state"] == "closed" and live_q["outcome"] == "expired"
          and live_q["reason"] == "ttl_expired"
          and any("expired" in m for m in alerts_about(queued["live"]["id"]))
          and hub_audit("command_expired", queued["live"]["id"], "expires_at="),
          (expired_ids, live_q, alerts_about(queued["live"]["id"])))
    kept_row = hosts.get_command(kept["id"])
    check("expire_commands leaves a not-yet-due command on the current invite queued",
          kept["id"] not in expired_ids and kept_row["state"] == "queued",
          kept_row)

    alerted_ids = hosts.check_overdue_commands(now_ts=sweep_ts)
    for key, reason, label in quiet:
        row = hosts.get_command(delivered[key]["id"])
        detail_msg = f"{reason.replace('_', ' ')} before a result; the action may have run"
        check(f"check_overdue_commands closes a delivered command ({label}) as {reason} with no alert",
              row["state"] == "closed" and row["outcome"] == "failed" and row["reason"] == reason
              and row["detail"] == detail_msg and row["overdue_alerted_at"] is None
              and delivered[key]["id"] not in alerted_ids and not alerts_about(delivered[key]["id"])
              and hub_audit("command_failed", delivered[key]["id"], detail_msg),
              (alerted_ids, row, alerts_about(delivered[key]["id"])))
    live_d = hosts.get_command(delivered["live"]["id"])
    check("check_overdue_commands still alerts a delivered command on the current invite",
          delivered["live"]["id"] in alerted_ids
          and live_d["state"] == "delivered" and live_d["overdue_alerted_at"] is not None
          and any("no result yet" in m for m in alerts_about(delivered["live"]["id"]))
          and hub_audit("command_result_overdue", delivered["live"]["id"], "delivered_at="),
          (alerted_ids, live_d, alerts_about(delivered["live"]["id"])))

    for name in orphan_hosts.values():
        hosts.forget_host(name)

    # Cleanup throwaway hosts and agent invite
    core.revoke_invite(AGENT_CALLER)
    for h in (H1, H2, H3, HF, HF2, HF_UNREG):
        hosts.forget_host(h)

    print(f"\n{'ALL PASSED' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
