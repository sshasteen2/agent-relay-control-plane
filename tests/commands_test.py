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
        lambda: hosts.queue_command(H1, "status.get", {}, issued_by=""),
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
        lambda: hosts.queue_command(H1, "status.get", {}, issued_by="agent-x"),
        code="unauthorized", status=403,
    )
    check("queue refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    e = expect_host_error(
        "actor without commands.issue cannot set_tier_ceiling",
        lambda: hosts.set_tier_ceiling(H1, 2, actor="agent-x"),
        code="unauthorized", status=403,
    )
    check("ceiling refusal names commands.issue", e is not None and "commands.issue" in str(e), e)
    e = expect_host_error(
        "actor without commands.issue cannot cancel_command",
        lambda: hosts.cancel_command("cmd_nope", actor="agent-x"),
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
        owned = hosts.queue_command(H1, "status.get", {}, issued_by=owner)
        check("owner-class identity not named human can queue_command",
              owned["state"] == "queued" and owned["issued_by"] == owner, owned)
        raised = hosts.set_tier_ceiling(H1, 2, actor=owner)
        check("owner-class identity not named human can set_tier_ceiling",
              raised["tier_ceiling"] == 2, raised)
        hosts.set_tier_ceiling(H1, 1, actor=owner)
        gone = hosts.cancel_command(owned["id"], actor=owner)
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
            v_after = observer.execute("PRAGMA data_version").fetchone()[0]
            observer.close()
            check("opening _con() and expire_commands() with nothing due performs zero writes",
                  v_before == v_after, (v_before, v_after))

            # Sabotage check: adding a dummy column must not break named-column INSERTs
            with hosts._con() as con:
                con.execute("ALTER TABLE host_commands ADD COLUMN dummy_extra TEXT")
            c_dummy = queue("iso-host", "status.get", {})
            check("queue_command uses named columns (survives extra column on host_commands)",
                  c_dummy["state"] == "queued")
        finally:
            core.DB_PATH = orig_db

    # Cleanup throwaway hosts
    for h in (H1, H2, H3):
        hosts.forget_host(h)

    print(f"\n{'ALL PASSED' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
