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

    # --- 2. Human-only, unregistered host, capability gate, ceiling gate
    expect_host_error(
        "non-human cannot queue_command",
        lambda: hosts.queue_command(H1, "status.get", {}, issued_by="agent-x"),
        code="unauthorized", status=403,
    )
    expect_host_error(
        "non-human cannot set_tier_ceiling",
        lambda: hosts.set_tier_ceiling(H1, 2, actor="agent-x"),
        code="unauthorized", status=403,
    )
    expect_host_error(
        "unregistered host refused with unknown_host",
        lambda: hosts.queue_command(f"no-such-{RUN}", "status.get", {}),
        code="unknown_host",
    )
    expect_host_error(
        "action not advertised by host refused with unsupported_action",
        lambda: hosts.queue_command(H2, "agent.wake", {"agent": "scribe"}),
        code="unsupported_action",
    )
    expect_host_error(
        "action above default ceiling 1 refused with unauthorized",
        lambda: hosts.queue_command(H1, "agent.wake", {"agent": "scribe"}),
        code="unauthorized", status=403,
    )

    # --- 3. Tier 4 ignores ceiling (works at ceiling 1), still needs agent.answer advertised
    c_ans = hosts.queue_command(
        H1, "agent.answer", {"escalation_id": "esc_1", "option": "yes"},
    )
    check("tier 4 (agent.answer) ignores ceiling 1",
          c_ans["tier"] == 4 and c_ans["state"] == "queued" and c_ans["escalation_id"] == "esc_1",
          c_ans)
    expect_host_error(
        "tier 4 still requires agent.answer to be advertised",
        lambda: hosts.queue_command(H2, "agent.answer", {"escalation_id": "esc_1", "option": "yes"}),
        code="unsupported_action",
    )
    hosts.cancel_command(c_ans["id"])

    # --- 4. Action & argument validation against spec §5 table
    hosts.set_tier_ceiling(H1, 3)

    expect_host_error(
        "unknown action refused with bad_request",
        lambda: hosts.queue_command(H1, "agent.reboot", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "status.get refuses unexpected args",
        lambda: hosts.queue_command(H1, "status.get", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.wake requires agent",
        lambda: hosts.queue_command(H1, "agent.wake", {}),
        code="bad_request",
    )
    expect_host_error(
        "agent.wake refuses extra keys",
        lambda: hosts.queue_command(H1, "agent.wake", {"agent": "scribe", "extra": 1}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt requires text",
        lambda: hosts.queue_command(H1, "agent.prompt", {"agent": "scribe"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt refuses bool timeout_s",
        lambda: hosts.queue_command(H1, "agent.prompt",
                                    {"agent": "scribe", "text": "hi", "timeout_s": True}),
        code="bad_request",
    )
    expect_host_error(
        "agent.prompt refuses non-positive timeout_s",
        lambda: hosts.queue_command(H1, "agent.prompt",
                                    {"agent": "scribe", "text": "hi", "timeout_s": 0}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses invalid mode",
        lambda: hosts.queue_command(H1, "agent.start",
                                    {"agent": "a", "harness": "claude", "mode": "daemon"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.start refuses non-string args list",
        lambda: hosts.queue_command(H1, "agent.start",
                                    {"agent": "a", "harness": "claude", "mode": "resident",
                                     "args": [1, 2]}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer requires option or text",
        lambda: hosts.queue_command(H1, "agent.answer", {"escalation_id": "esc_2"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses invalid option id chars",
        lambda: hosts.queue_command(H1, "agent.answer",
                                    {"escalation_id": "esc_2", "option": "Bad Option!"}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses text over 2000 chars",
        lambda: hosts.queue_command(H1, "agent.answer",
                                    {"escalation_id": "esc_2", "text": "x" * 2001}),
        code="bad_request",
    )
    expect_host_error(
        "agent.answer refuses escalation_id over 128 chars",
        lambda: hosts.queue_command(H1, "agent.answer",
                                    {"escalation_id": "e" * 129, "option": "yes"}),
        code="bad_request",
    )

    # Valid commands across all tiers
    c_s = hosts.queue_command(H1, "status.get", {})
    c_w = hosts.queue_command(H1, "agent.wake", {"agent": "scribe"})
    c_p = hosts.queue_command(H1, "agent.prompt",
                              {"agent": "scribe", "text": "run tests", "timeout_s": 30})
    c_i = hosts.queue_command(H1, "agent.interrupt", {"agent": "scribe"})
    c_st = hosts.queue_command(H1, "agent.start",
                               {"agent": "worker", "harness": "claude-code",
                                "mode": "resident", "cwd": "/tmp", "args": ["--fast"]})
    c_sp = hosts.queue_command(H1, "agent.stop", {"agent": "worker"})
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
    c_8k = hosts.queue_command(H1, "agent.prompt", {"agent": "scribe", "text": "a" * 8192})
    check("agent.prompt accepts exactly 8192 UTF-8 bytes", len(c_8k["args"]["text"]) == 8192)
    expect_host_error(
        "agent.prompt refuses 8193 ASCII bytes",
        lambda: hosts.queue_command(H1, "agent.prompt", {"agent": "scribe", "text": "a" * 8193}),
        code="bad_request",
    )
    # 2049 4-byte emoji = 8196 UTF-8 bytes (< 8192 chars, > 8192 bytes)
    expect_host_error(
        "agent.prompt counts UTF-8 bytes, not characters",
        lambda: hosts.queue_command(H1, "agent.prompt", {"agent": "scribe", "text": "\U0001f680" * 2049}),
        code="bad_request",
    )

    # --- 6. Ceiling validation (1-3) and lowering rejects queued commands above it
    expect_host_error("ceiling 0 refused", lambda: hosts.set_tier_ceiling(H1, 0), code="bad_request")
    expect_host_error("ceiling 4 refused", lambda: hosts.set_tier_ceiling(H1, 4), code="bad_request")
    expect_host_error("ceiling bool refused", lambda: hosts.set_tier_ceiling(H1, True), code="bad_request")

    c_t4 = hosts.queue_command(H1, "agent.answer", {"escalation_id": "esc_keep", "option": "ok"})
    lower_res = hosts.set_tier_ceiling(H1, 1)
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
    check("lowering ceiling alerts the human",
          any(c_w["id"] in a and "ceiling lowered" in a for a in alerts_about(H1)))
    check("host_ceiling audited with human actor_class",
          any(e["actor"] == "human" and e["actor_class"] == "human"
              and e["action"] == "host_ceiling" and e["target"] == H1
              for e in hosts.list_audit(500)))

    # --- 7. Cancel works only on queued commands
    cancelled = hosts.cancel_command(c_t4["id"])
    check("cancel closes queued command as rejected/cancelled",
          cancelled["state"] == "closed" and cancelled["outcome"] == "rejected"
          and cancelled["reason"] == "cancelled", cancelled)
    expect_host_error(
        "cancelling already-closed command refused",
        lambda: hosts.cancel_command(c_t4["id"]),
        code="bad_request",
    )
    # Mark c_s delivered directly in DB to verify delivered commands can't be cancelled
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET state='delivered', delivered_at=? WHERE id=?",
                    (core.now(), c_s["id"]))
    expect_host_error(
        "cancelling delivered command refused",
        lambda: hosts.cancel_command(c_s["id"]),
        code="bad_request",
    )
    expect_host_error(
        "non-human cannot cancel_command",
        lambda: hosts.cancel_command(c_s["id"], actor="agent-x"),
        code="unauthorized", status=403,
    )

    # --- 8. Expiry: --expires capped at TTL, and watchdog expire_commands
    c_short = hosts.queue_command(H1, "status.get", {}, expires_in=60)
    c_long = hosts.queue_command(H1, "status.get", {}, expires_in=hosts.COMMAND_TTL_SECONDS * 10)
    dt_short = datetime.fromisoformat(c_short["expires_at"]) - datetime.fromisoformat(c_short["issued_at"])
    dt_long = datetime.fromisoformat(c_long["expires_at"]) - datetime.fromisoformat(c_long["issued_at"])
    check("shorter expires_in honored", dt_short == timedelta(seconds=60), dt_short)
    check("longer expires_in capped at COMMAND_TTL_SECONDS",
          dt_long == timedelta(seconds=hosts.COMMAND_TTL_SECONDS), dt_long)
    expect_host_error(
        "non-positive expires_in refused",
        lambda: hosts.queue_command(H1, "status.get", {}, expires_in=0),
        code="bad_request",
    )
    # Expire c_short by passing a future timestamp to expire_commands
    future_ts = (datetime.fromisoformat(c_short["expires_at"]) + timedelta(seconds=1)).isoformat(timespec="seconds")
    expired = hosts.expire_commands(now_ts=future_ts)
    check("expire_commands closes overdue queued command as expired",
          c_short["id"] in expired and c_long["id"] not in expired, expired)
    c_short_after = hosts.get_command(c_short["id"])
    check("expired command has state=closed outcome=expired",
          c_short_after["state"] == "closed" and c_short_after["outcome"] == "expired",
          c_short_after)
    check("expired command alerts human",
          any(c_short["id"] in a and "expired" in a for a in alerts_about(H1)))
    hosts.cancel_command(c_long["id"])

    # --- 9. 100 queued commands per host cap
    queued_ids = [hosts.queue_command(H2, "status.get", {})["id"] for _ in range(100)]
    check("100 queued commands allowed for one host", len(queued_ids) == 100)
    expect_host_error(
        "101st queued command for same host refused with rate_limited (429)",
        lambda: hosts.queue_command(H2, "status.get", {}),
        code="rate_limited", status=429,
    )
    # Another host still has its own quota
    c_other = hosts.queue_command(H1, "status.get", {})
    check("100-command cap is per-host", c_other["state"] == "queued")
    hosts.cancel_command(c_other["id"])
    # Cancelling one on H2 frees a slot
    hosts.cancel_command(queued_ids[0])
    c_101 = hosts.queue_command(H2, "status.get", {})
    check("cancelling one queued command frees a slot", c_101["state"] == "queued")

    # --- 10. Revoke, re-invite, and forget sweeps
    # 10a. Re-invite (mark_host_invite) on H1: c_s is delivered, queue one more + open escalation
    hosts.set_tier_ceiling(H1, 3)
    c_reinv = hosts.queue_command(H1, "agent.wake", {"agent": "scribe"})
    with hosts._con() as con:
        con.execute(
            """INSERT INTO host_escalations (
                   host, escalation_id, invite_hash, agent, kind, text, options, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (H1, "esc_reinv", core._hash(t1), "scribe", "question", "proceed?", "[]", core.now()))
    core.create_invite(H1)
    hosts.mark_host_invite(H1)
    check("re-invite rejects queued command with invite_replaced",
          hosts.get_command(c_reinv["id"])["outcome"] == "rejected"
          and hosts.get_command(c_reinv["id"])["reason"] == "invite_replaced")
    check("re-invite closes delivered command as failed with alert",
          hosts.get_command(c_s["id"])["outcome"] == "failed"
          and any(c_s["id"] in a and "failed" in a for a in alerts_about(H1)))
    with hosts._con() as con:
        esc = con.execute("SELECT closed_at, close_reason FROM host_escalations "
                          "WHERE host=? AND escalation_id=?", (H1, "esc_reinv")).fetchone()
    check("re-invite closes open escalations",
          esc is not None and esc["closed_at"] is not None and esc["close_reason"] == "invite_replaced",
          dict(esc) if esc else None)
    h1_after = next(h for h in hosts.list_hosts() if h["name"] == H1)
    check("re-invite resets tier_ceiling to 1", h1_after["tier_ceiling"] == 1, h1_after["tier_ceiling"])

    # 10b. Revoke (unmark_host_invite) on H2 (which has 100 queued commands)
    hosts.set_tier_ceiling(H2, 2)
    hosts.unmark_host_invite(H2)
    core.revoke_invite(H2)
    check("revoke rejects all queued commands on host",
          len(hosts.list_commands(host=H2, open_only=True, limit=200)) == 0
          and hosts.get_command(c_101["id"])["outcome"] == "rejected"
          and hosts.get_command(c_101["id"])["reason"] == "invite_revoked")
    h2_after = next(h for h in hosts.list_hosts() if h["name"] == H2)
    check("revoke resets tier_ceiling to 1", h2_after["tier_ceiling"] == 1, h2_after["tier_ceiling"])
    expect_host_error(
        "queuing on revoked host refused",
        lambda: hosts.queue_command(H2, "status.get", {}),
        code="unauthorized", status=403,
    )

    # 10c. Forget host on H3
    hosts.set_tier_ceiling(H3, 2)
    c_fgt = hosts.queue_command(H3, "agent.wake", {"agent": "scribe"})
    hosts.forget_host(H3)
    check("forget_host rejects queued commands with host_forgotten",
          hosts.get_command(c_fgt["id"])["outcome"] == "rejected"
          and hosts.get_command(c_fgt["id"])["reason"] == "host_forgotten")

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
          r.returncode == 0 and f"{low_id}  agent.wake  scribe" in r.stdout,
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
            c_dummy = hosts.queue_command("iso-host", "status.get", {})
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
