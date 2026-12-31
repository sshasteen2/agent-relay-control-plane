"""End-to-end tests for hub escalations (step 7: host_escalate, cards, suppression, CLI).

Run against a running local or public relay:
  python tests/escalations_test.py http://127.0.0.1:8799
"""
import asyncio
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp.client.client import Client

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent_relay import core, hosts  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RUN = uuid.uuid4().hex[:6]
H1, H2, H3 = f"esc-h1-{RUN}", f"esc-h2-{RUN}", f"esc-h3-{RUN}"
ALL_ACTIONS = list(hosts.COMMAND_ACTIONS)

failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        failures += 1


def answer(escalation_id, **kw):
    kw.setdefault("issued_by", core.HUMAN)
    return hosts.answer_escalation(escalation_id, **kw)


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
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-m", "agent_relay", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
    )


def alerts_bodies():
    return [m["body"] for m in core.read_thread("alerts", 500)]


def setup_host(name, actions):
    token = core.create_invite(name)
    hosts.mark_host_invite(name)
    hosts.host_register(
        name, v=1, name=name, os="linux", host_agent="0.4.0",
        drivers=["herdr"], actions=actions,
    )
    return token


def sample_question(esc_id, agent="reviewer", **extra):
    return {
        "v": 1,
        "escalation_id": esc_id,
        "agent": agent,
        "kind": "question",
        "text": "Run the integration test suite (4 min)?",
        "options": [
            {"id": "yes", "label": "Yes, run it", "risk": "normal"},
            {"id": "always", "label": "Always run", "risk": "standing-permission"},
            {"id": "mystery", "label": "Mystery risk", "risk": "elevated"},
        ],
        "ts": "2020-01-01T00:00:00Z",
        **extra,
    }


def sample_blocked(esc_id, agent="scribe", **extra):
    return {
        "v": 1,
        "escalation_id": esc_id,
        "agent": agent,
        "kind": "blocked",
        "text": "Agent is waiting on input.",
        "options": [
            {"id": "wake", "label": "Wake agent", "risk": "normal"},
            {"id": "prompt", "label": "Send prompt", "risk": "normal"},
            {"id": "interrupt", "label": "Interrupt turn", "risk": "normal"},
            {"id": "ignore", "label": "Ignore", "risk": "normal"},
        ],
        **extra,
    }


async def main():
    t1 = setup_host(H1, ALL_ACTIONS)
    t2 = setup_host(H2, ["status.get", "agent.wake", "agent.prompt"])
    t3 = setup_host(H3, ALL_ACTIONS)
    ag_name = f"esc-ag-{RUN}"
    ag_token = core.create_invite(ag_name)

    # --- 1. REST /api and MCP exposure
    code, api_info = http_get(f"/a/{t1}/api")
    rest_tools = set((api_info or {}).get("tools", {}))
    check("GET /api exposes host_escalate",
          code == 200 and "host_escalate" in rest_tools, (code, rest_tools))
    forbidden = {
        "answer_escalation", "list_escalations", "queue_command",
        "set_tier_ceiling", "cancel_command",
    }
    check("GET /api has no escalation-answering or listing tools",
          rest_tools.isdisjoint(forbidden), rest_tools & forbidden)
    async with Client(f"{BASE}/a/{t1}/mcp") as c:
        mcp_tools = {t.name for t in (await c.list_tools()).tools}
    check("MCP tool list exposes host_escalate",
          "host_escalate" in mcp_tools, mcp_tools)
    check("MCP tool list has no escalation-answering or listing tools",
          mcp_tools.isdisjoint(forbidden), mcp_tools & forbidden)

    # --- 2. Auth, versioning, unknown fields, and unregistered host on host_escalate
    code, body = http_post("/api/host_escalate", sample_question(f"esc-noauth-{RUN}"))
    check("REST host_escalate without invite refused with 401 unauthorized",
          code == 401 and (body or {}).get("error", {}).get("code") == "unauthorized",
          (code, body))

    code, body = http_post(
        "/api/host_escalate", sample_question(f"esc-bogus-{RUN}"),
        headers={"Authorization": "Bearer bogus_token_0123456789abcdef"},
    )
    check("REST host_escalate with bogus Bearer token refused with 401",
          code == 401, (code, body))

    code, body = http_post(
        f"/a/{ag_token}/api/host_escalate", sample_question(f"esc-ag-{RUN}"),
    )
    check("REST host_escalate with agent invite refused with 403 unauthorized",
          code == 403 and (body or {}).get("error", {}).get("code") == "unauthorized",
          (code, body))

    v0_payload = sample_question(f"esc-v0-{RUN}", v=0)
    code, body = http_post(f"/a/{t1}/api/host_escalate", v0_payload)
    check("v0 host_escalate gets 400 flat string unsupported_version",
          code == 400 and isinstance((body or {}).get("error"), str)
          and "unsupported_version" in body["error"], (code, body))

    omitted_v = sample_question(f"esc-nov-{RUN}")
    del omitted_v["v"]
    code, body = http_post(f"/a/{t1}/api/host_escalate", omitted_v)
    check("omitted-v host_escalate gets 400 flat string unsupported_version",
          code == 400 and isinstance((body or {}).get("error"), str)
          and "unsupported_version" in body["error"], (code, body))

    code, body = http_post(
        f"/a/{t1}/api/host_escalate", sample_question(f"esc-v99-{RUN}", v=99),
    )
    check("v=99 host_escalate gets structured unsupported_version with versions",
          code == 400 and (body or {}).get("error", {}).get("code") == "unsupported_version"
          and (body or {}).get("error", {}).get("versions") == [0, 1], (code, body))

    unreg = f"esc-unreg-{RUN}"
    t_unreg = core.create_invite(unreg)
    hosts.mark_host_invite(unreg)
    code, body = http_post(
        f"/a/{t_unreg}/api/host_escalate", sample_question(f"esc-unreg-{RUN}"),
    )
    check("unregistered host_escalate gets 400 unknown_host",
          code == 400 and (body or {}).get("error", {}).get("code") == "unknown_host",
          (code, body))

    # --- 3. Card limits & validation (refuse with bad_request, never cut)
    expect_host_error(
        "empty escalation_id refused",
        lambda: hosts.host_escalate(H1, escalation_id="  ", agent="a", kind="question",
                                    text="hi", options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "escalation_id > 128 chars refused",
        lambda: hosts.host_escalate(H1, escalation_id="e" * 129, agent="a", kind="question",
                                    text="hi", options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "empty agent refused",
        lambda: hosts.host_escalate(H1, escalation_id=f"e-noag-{RUN}", agent="",
                                    kind="question", text="hi",
                                    options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "invalid kind refused",
        lambda: hosts.host_escalate(H1, escalation_id=f"e-kind-{RUN}", agent="a",
                                    kind="alert", text="hi",
                                    options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "empty question text refused",
        lambda: hosts.host_escalate(H1, escalation_id=f"e-notxt-{RUN}", agent="a",
                                    kind="question", text="  ",
                                    options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "text > 2000 Unicode chars refused",
        lambda: hosts.host_escalate(H1, escalation_id=f"e-bigtxt-{RUN}", agent="a",
                                    kind="question", text="\u00e9" * 2001,
                                    options=[{"id": "ok", "label": "OK"}], v=1),
        code="bad_request",
    )
    expect_host_error(
        "0 options refused",
        lambda: hosts.host_escalate(H1, escalation_id=f"e-0opt-{RUN}", agent="a",
                                    kind="question", text="hi", options=[], v=1),
        code="bad_request",
    )
    expect_host_error(
        "9 options refused",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-9opt-{RUN}", agent="a", kind="question", text="hi",
            options=[{"id": f"o{i}", "label": f"Opt {i}"} for i in range(9)], v=1,
        ),
        code="bad_request",
    )
    expect_host_error(
        "invalid option id (uppercase) refused",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-badid-{RUN}", agent="a", kind="question", text="hi",
            options=[{"id": "BadID", "label": "Bad"}], v=1,
        ),
        code="bad_request",
    )
    expect_host_error(
        "option id > 64 chars refused",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-longid-{RUN}", agent="a", kind="question", text="hi",
            options=[{"id": "a" * 65, "label": "Long"}], v=1,
        ),
        code="bad_request",
    )
    expect_host_error(
        "duplicate option id within card refused",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-dupid-{RUN}", agent="a", kind="question", text="hi",
            options=[{"id": "yes", "label": "Yes"}, {"id": "yes", "label": "Yes 2"}], v=1,
        ),
        code="bad_request",
    )
    expect_host_error(
        "option label > 80 chars refused",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-longlbl-{RUN}", agent="a", kind="question", text="hi",
            options=[{"id": "yes", "label": "L" * 81}], v=1,
        ),
        code="bad_request",
    )
    expect_host_error(
        "generic blocked card rejects non-generic option id",
        lambda: hosts.host_escalate(
            H1, escalation_id=f"e-badblk-{RUN}", agent="a", kind="blocked", text="hi",
            options=[{"id": "yes", "label": "Yes"}], v=1,
        ),
        code="bad_request",
    )

    # Boundary valid values: 2000 multi-byte Unicode chars, 128-char id, 8 options, 80-char label
    max_esc_id = f"e-{RUN}-" + ("x" * (128 - len(f"e-{RUN}-")))
    r_max = hosts.host_escalate(
        H1, escalation_id=max_esc_id, agent="boundary-ag", kind="question",
        text="\u00e9" * 2000,
        options=[{"id": f"opt_{i}", "label": "L" * 80, "risk": "normal"} for i in range(8)],
        v=1,
    )
    check("boundary limits (128-char id, 2000 Unicode chars, 8 options, 80-char label) accepted",
          r_max == {"v": 1, "ok": True, "escalation_id": max_esc_id, "duplicate": False},
          r_max)

    # --- 4. REST (Bearer) + MCP host_escalate, dedupe, receive clock, alert card, unknown risk
    esc_q1 = f"esc-q1-{RUN}"
    before_alerts = len(alerts_bodies())
    code, body = http_post(
        "/api/host_escalate",
        sample_question(esc_q1, agent="reviewer", unknown_future_field="ignored"),
        headers={"Authorization": f"Bearer {t1}"},
    )
    check("REST host_escalate over Bearer succeeds (and preserves payload 'agent', ignores unknown fields)",
          code == 200 and body == {"v": 1, "ok": True, "escalation_id": esc_q1, "duplicate": False},
          (code, body))

    # Verify stored row uses hub's own receive time, not skewed host ts, and preserves agent='reviewer'
    with hosts._con() as con:
        erow = con.execute(
            "SELECT * FROM host_escalations WHERE host=? AND escalation_id=?",
            (H1, esc_q1)).fetchone()
    check("host_escalate stores payload agent (not host name) and hub receive clock",
          erow is not None and erow["agent"] == "reviewer"
          and erow["ts"] == "2020-01-01T00:00:00Z"
          and not erow["created_at"].startswith("2020-"),
          dict(erow) if erow else None)
    stored_opts = json.loads(erow["options"])
    check("unknown risk ('elevated') fails safe to 'standing-permission'",
          next(o for o in stored_opts if o["id"] == "mystery")["risk"] == "standing-permission",
          stored_opts)

    new_alerts = alerts_bodies()[before_alerts:]
    check("host_escalate posts one alert card with id, agent, options, and standing-permission markers",
          len(new_alerts) == 1
          and esc_q1 in new_alerts[0]
          and "reviewer" in new_alerts[0]
          and "always: Always run [standing-permission]" in new_alerts[0]
          and "mystery: Mystery risk [standing-permission]" in new_alerts[0],
          new_alerts)

    # Dedupe: repeat returns duplicate=True, no second alert, zero DB writes
    with hosts._con() as con:
        dv_before = con.execute("PRAGMA data_version").fetchone()[0]
    code2, body2 = http_post(
        "/api/host_escalate", sample_question(esc_q1, agent="reviewer"),
        headers={"Authorization": f"Bearer {t1}"},
    )
    with hosts._con() as con:
        dv_after = con.execute("PRAGMA data_version").fetchone()[0]
    check("duplicate host_escalate returns duplicate=True without second alert or DB write",
          code2 == 200
          and body2 == {"v": 1, "ok": True, "escalation_id": esc_q1, "duplicate": True}
          and len(alerts_bodies()) == before_alerts + 1
          and dv_before == dv_after,
          (code2, body2, len(alerts_bodies()) - before_alerts, dv_before, dv_after))

    # MCP host_escalate
    esc_mcp = f"esc-mcp-{RUN}"
    async with Client(f"{BASE}/a/{t1}/mcp") as c:
        res_mcp = mcp_data(await c.call_tool("host_escalate", sample_question(esc_mcp, agent="mcp-ag")))
    check("MCP host_escalate succeeds",
          res_mcp == {"v": 1, "ok": True, "escalation_id": esc_mcp, "duplicate": False},
          res_mcp)

    # Audit log has host_escalate with actor_class='host'
    aud = hosts.list_audit(50)
    check("audit_log records host_escalate with actor_class=host",
          any(r["action"] == "host_escalate" and r["actor"] == H1
              and r["actor_class"] == "host" and esc_q1 in r["detail"] for r in aud),
          aud[-5:])

    # --- 5. Suppress 'newly blocked' alert while escalation is open; close on non-blocked heartbeat
    before_hb_alerts = len(alerts_bodies())
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "other-ag", "harness": "hermes", "state": "blocked"},
    ])
    hb_alerts = alerts_bodies()[before_hb_alerts:]
    check("open escalation suppresses heartbeat 'newly blocked' alert for (host, agent)",
          not any("reviewer" in a and "is blocked" in a for a in hb_alerts), hb_alerts)
    check("heartbeat 'newly blocked' alert still fires for another agent on same host",
          any("other-ag" in a and "is blocked" in a for a in hb_alerts), hb_alerts)

    # Non-blocked heartbeat closes the open escalation for 'mcp-ag'
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "mcp-ag", "harness": "claude-code", "state": "working"},
    ])
    with hosts._con() as con:
        mcp_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H1, esc_mcp)).fetchone()
    check("non-blocked heartbeat closes open escalation (reason=agent_unblocked)",
          mcp_row is not None and mcp_row["closed_at"] is not None
          and mcp_row["close_reason"] == "agent_unblocked",
          dict(mcp_row) if mcp_row else None)

    # Now mcp-ag becoming blocked again DOES fire the normal alert
    before_reblock = len(alerts_bodies())
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "mcp-ag", "harness": "claude-code", "state": "blocked"},
    ])
    reblock_alerts = alerts_bodies()[before_reblock:]
    check("after escalation closes, 'newly blocked' alert resumes",
          any("mcp-ag" in a and "is blocked" in a for a in reblock_alerts), reblock_alerts)

    # Heartbeat omitting a previously listed agent closes its open escalation (reason=agent_gone)
    esc_vanish = f"esc-vanish-{RUN}"
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "vanish-ag", "harness": "claude-code", "state": "blocked"},
    ])
    hosts.host_escalate(H1, **sample_question(esc_vanish, agent="vanish-ag"))
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
    ])
    with hosts._con() as con:
        vanish_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H1, esc_vanish)).fetchone()
    check("heartbeat omitting agent closes open escalation (reason=agent_gone)",
          vanish_row is not None and vanish_row["closed_at"] is not None
          and vanish_row["close_reason"] == "agent_gone",
          dict(vanish_row) if vanish_row else None)
    aud_vanish = hosts.list_audit(20)
    check("vanished-agent escalation close is audited",
          any(r["action"] == "escalation_closed" and r["target"] == f"{H1}/vanish-ag"
              and esc_vanish in r["detail"] and "reason=agent_gone" in r["detail"]
              for r in aud_vanish),
          aud_vanish[-5:])
    expect_host_error(
        "answering escalation closed by vanished agent returns stale_escalation",
        lambda: answer(esc_vanish, host=H1, option="yes"),
        code="stale_escalation",
    )
    before_return = len(alerts_bodies())
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "vanish-ag", "harness": "claude-code", "state": "blocked"},
    ])
    return_alerts = alerts_bodies()[before_return:]
    check("vanished agent returning blocked fires 'newly blocked' alert (not suppressed)",
          any("vanish-ag" in a and "is blocked" in a for a in return_alerts), return_alerts)
    esc_return = f"esc-return-{RUN}"
    before_new_esc = len(alerts_bodies())
    r_ret = hosts.host_escalate(H1, **sample_question(esc_return, agent="vanish-ag"))
    new_esc_alerts = alerts_bodies()[before_new_esc:]
    check("vanished agent returning blocked can open a fresh escalation card and alert",
          r_ret.get("duplicate") is False
          and any(esc_return in a for a in new_esc_alerts),
          (r_ret, new_esc_alerts))
    # Leave H1's agent list with reviewer blocked and vanish-ag working so later tests start clean
    hosts.host_heartbeat(H1, v=1, agents=[
        {"agent": "reviewer", "harness": "claude-code", "state": "blocked"},
        {"agent": "vanish-ag", "harness": "claude-code", "state": "working"},
    ])

    # --- 6. Answering question cards: commands.issue, tier 4 bypasses ceiling 1, standing-permission,
    #        one in flight, retry after failure/expiry, host_result applied closes card, TTL outlive
    def expect_type_error(label, fn):
        try:
            fn()
            check(label, False, "succeeded unexpectedly")
        except TypeError:
            check(label, True)

    expect_type_error("answer_escalation has no default actor",
                      lambda: hosts.answer_escalation(esc_q1, option="yes"))
    e = expect_host_error(
        "actor without commands.issue cannot answer_escalation",
        lambda: answer(esc_q1, option="yes", issued_by="agent"),
        code="unauthorized", status=403,
    )
    check("answer refusal names commands.issue",
          e is not None and "commands.issue" in str(e), e)
    refused = [x for x in hosts.list_audit(50)
               if x["result"] == "refused" and x["actor"] == "agent"
               and x["action"] == "escalation_answered"]
    check("answer refusal is audited with actor_class 'agent'",
          bool(refused) and refused[-1]["actor_class"] == "agent"
          and "commands.issue" in (refused[-1]["detail"] or ""), refused[-1:])

    owner = f"esc-owner-{RUN}"
    esc_owner = f"esc-owner-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_owner, agent="owner-ag"))
    with core._db() as con:
        con.execute("INSERT INTO identity_classes VALUES (?, 'owner')", (owner,))
    try:
        owned = answer(esc_owner, option="yes", issued_by=owner)
        check("owner-class identity not named human can answer_escalation",
              owned["command"]["issued_by"] == owner and owned["action"] == "agent.answer",
              owned)
        answered = [e for e in hosts.list_audit(30)
                    if e["actor"] == owner and e["action"] == "escalation_answered"]
        check("a non-human owner answer is audited as human, not agent",
              bool(answered) and answered[-1]["actor_class"] == "human", answered[-1:])
        hosts.cancel_command(owned["command"]["id"], actor=owner)
    finally:
        with core._db() as con:
            con.execute("DELETE FROM identity_classes WHERE identity=?", (owner,))
    expect_host_error(
        "standing-permission option refused without confirmation",
        lambda: answer(esc_q1, option="always"),
        code="bad_request",
    )
    expect_host_error(
        "unknown-risk option refused without standing-permission confirmation",
        lambda: answer(esc_q1, option="mystery"),
        code="bad_request",
    )

    esc_norisk = f"esc-norisk-{RUN}"
    hosts.host_escalate(
        H1, escalation_id=esc_norisk, agent="norisk-ag", kind="question",
        text="Proceed?", v=1,
        options=[{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}],
    )
    with hosts._con() as con:
        norisk_opts = json.loads(con.execute(
            "SELECT options FROM host_escalations WHERE host=? AND escalation_id=?",
            (H1, esc_norisk)).fetchone()["options"])
    check("omitted risk on a question option is stored as standing-permission",
          {o["id"]: o["risk"] for o in norisk_opts} == {
              "yes": "standing-permission", "no": "standing-permission"},
          norisk_opts)
    expect_host_error(
        "omitted-risk question option refused without confirmation",
        lambda: answer(esc_norisk, option="yes"),
        code="bad_request",
    )
    ans_norisk = answer(esc_norisk, option="yes", confirm_standing_permission=True)
    check("omitted-risk question option succeeds with confirmation",
          ans_norisk["action"] == "agent.answer"
          and ans_norisk["command"]["args"] == {"escalation_id": esc_norisk, "option": "yes"},
          ans_norisk)
    hosts.cancel_command(ans_norisk["command"]["id"], actor=core.HUMAN)

    esc_both = f"esc-both-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_both, agent="both-ag"))
    e_both = expect_host_error(
        "question answer with both option and text is refused",
        lambda: answer(esc_both, option="yes", text="and also this"),
        code="bad_request",
    )
    check("question both-fields message says to pass either",
          e_both is not None and "Pass either an option or --text" in str(e_both), e_both)
    with hosts._con() as con:
        both_cmd = con.execute(
            "SELECT id FROM host_commands WHERE host=? AND escalation_id=?",
            (H1, esc_both)).fetchone()
    check("refusing both option and text queues nothing", both_cmd is None, both_cmd)

    # H1 is still at default tier_ceiling=1; tier 4 agent.answer must still queue!
    ans1 = answer(esc_q1, option="always", confirm_standing_permission=True)
    cmd1 = ans1["command"]
    check("standing-permission option succeeds with confirmation at tier_ceiling=1",
          ans1["action"] == "agent.answer" and not ans1["closed"]
          and cmd1["tier"] == 4 and cmd1["host"] == H1 and cmd1["agent"] == "reviewer"
          and cmd1["args"] == {"escalation_id": esc_q1, "option": "always"},
          ans1)

    with hosts._con() as con:
        erow_ans = con.execute(
            "SELECT answered_by, answer_command_id, closed_at FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H1, esc_q1)).fetchone()
    check("answer records answered_by and answer_command_id; card stays open until applied",
          erow_ans["answered_by"] == core.HUMAN
          and erow_ans["answer_command_id"] == cmd1["id"]
          and erow_ans["closed_at"] is None,
          dict(erow_ans))

    # Second answer while queued is refused
    expect_host_error(
        "second answer while first is queued is refused",
        lambda: answer(esc_q1, option="yes"),
        code="bad_request",
    )

    # Deliver via host_fetch; second answer while delivered is STILL refused
    fetched = await hosts.host_fetch(H1, wait_seconds=0, v=1)
    check("host_fetch delivers tier-4 agent.answer at ceiling 1",
          len(fetched["commands"]) == 1 and fetched["commands"][0]["id"] == cmd1["id"],
          fetched)
    expect_host_error(
        "second answer while first is delivered is refused",
        lambda: answer(esc_q1, option="yes"),
        code="bad_request",
    )

    # First answer fails -> escalation stays open and a second answer IS allowed
    hosts.host_result(H1, id=cmd1["id"], outcome="failed", detail="transient socket error", v=1)
    ans2 = answer(esc_q1, text="Actually run only unit tests.")
    cmd2 = ans2["command"]
    check("after failed answer, free-text answer is allowed",
          cmd2["action"] == "agent.answer"
          and cmd2["args"] == {"escalation_id": esc_q1, "text": "Actually run only unit tests."},
          ans2)

    # Deliver and apply -> escalation closes with close_reason='answered'
    fetched2 = await hosts.host_fetch(H1, wait_seconds=0, v=1)
    check("host_fetch delivers second answer",
          len(fetched2["commands"]) == 1 and fetched2["commands"][0]["id"] == cmd2["id"],
          fetched2)
    hosts.host_result(H1, id=cmd2["id"], outcome="applied", v=1)
    with hosts._con() as con:
        erow_closed = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H1, esc_q1)).fetchone()
    check("host_result outcome=applied closes escalation (reason=answered)",
          erow_closed["closed_at"] is not None and erow_closed["close_reason"] == "answered",
          dict(erow_closed))
    expect_host_error(
        "answering already-closed escalation returns stale_escalation",
        lambda: answer(esc_q1, option="yes"),
        code="stale_escalation",
    )

    # Free-text > 2000 Unicode chars refused
    esc_ft = f"esc-ft-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_ft, agent="ft-ag"))
    expect_host_error(
        "free-text answer > 2000 Unicode chars refused",
        lambda: answer(esc_ft, text="\u00e9" * 2001),
        code="bad_request",
    )

    # Retry after an expired answer (without waiting for watchdog)
    ans_exp = answer(esc_ft, option="yes", expires_in=60)
    past_iso = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
    with hosts._con() as con:
        con.execute("UPDATE host_commands SET expires_at=? WHERE id=?",
                    (past_iso, ans_exp["command"]["id"]))
    ans_after_exp = answer(esc_ft, option="yes")
    check("new answer allowed after previous queued answer expires",
          ans_after_exp["command"]["id"] != ans_exp["command"]["id"], ans_after_exp)

    # Answers outlive escalation alert TTL; list_escalations does zero writes
    esc_old = f"esc-old-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_old, agent="old-ag"))
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=hosts.ESCALATION_TTL_SECONDS + 300)).isoformat(
        timespec="seconds")
    with hosts._con() as con:
        con.execute("UPDATE host_escalations SET created_at=? WHERE host=? AND escalation_id=?",
                    (old_ts, H1, esc_old))
        dv_list_before = con.execute("PRAGMA data_version").fetchone()[0]
    default_list = hosts.list_escalations(host=H1)
    with hosts._con() as con:
        dv_list_after = con.execute("PRAGMA data_version").fetchone()[0]
    check("escalation past alert TTL drops out of default list_escalations with zero DB writes",
          all(e["escalation_id"] != esc_old for e in default_list)
          and dv_list_before == dv_list_after,
          ([e["escalation_id"] for e in default_list], dv_list_before, dv_list_after))
    all_list = hosts.list_escalations(host=H1, include_expired_ttl=True)
    check("include_expired_ttl=True shows old open escalation",
          any(e["escalation_id"] == esc_old for e in all_list))
    ans_old = answer(esc_old, option="yes")
    check("answering an escalation past its alert TTL still queues agent.answer",
          ans_old["command"]["action"] == "agent.answer", ans_old)

    # Host that doesn't advertise agent.answer refuses question answer with unsupported_action
    esc_noans = f"esc-noans-{RUN}"
    hosts.host_escalate(H2, **sample_question(esc_noans, agent="a2"))
    expect_host_error(
        "answering question card on host without agent.answer advertised returns unsupported_action",
        lambda: answer(esc_noans, option="yes"),
        code="unsupported_action",
    )

    # --- 7. Generic blocked cards (kind='blocked')
    esc_blk1 = f"esc-blk1-{RUN}"
    before_blk_alerts = len(alerts_bodies())
    hosts.host_escalate(H2, **sample_blocked(esc_blk1, agent="scribe"))
    blk_alerts = alerts_bodies()[before_blk_alerts:]
    check("generic blocked card at ceiling 1 offers only ignore and notes withheld ceiling + relay host-ceiling",
          len(blk_alerts) == 1
          and "ignore: Ignore" in blk_alerts[0]
          and "wake:" not in blk_alerts[0]
          and "withheld by tier ceiling 1" in blk_alerts[0]
          and f"relay host-ceiling {H2} 2" in blk_alerts[0],
          blk_alerts)

    blk_listed = [e for e in hosts.list_escalations(host=H2) if e["escalation_id"] == esc_blk1]
    check("list_escalations for generic blocked card at ceiling 1 offers only ignore + withheld_by_ceiling",
          len(blk_listed) == 1
          and [o["id"] for o in blk_listed[0]["offered_options"]] == ["ignore"]
          and blk_listed[0]["withheld_by_ceiling"] is True,
          blk_listed)

    expect_host_error(
        "answering generic blocked card with wake at ceiling 1 is refused by ceiling",
        lambda: answer(esc_blk1, option="wake"),
        code="unauthorized", status=403,
    )

    # Choosing ignore closes the card without queuing a command
    res_ign = answer(esc_blk1, option="ignore")
    check("generic blocked card 'ignore' closes card without queuing a command",
          res_ign["closed"] is True and res_ign["command"] is None, res_ign)
    with hosts._con() as con:
        ign_row = con.execute(
            "SELECT closed_at, close_reason, answered_by FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H2, esc_blk1)).fetchone()
    check("ignored generic card records closed_at, close_reason='ignored', answered_by",
          ign_row["closed_at"] is not None and ign_row["close_reason"] == "ignored"
          and ign_row["answered_by"] == core.HUMAN, dict(ign_row))

    # Raise H2 ceiling to 2 -> wake & prompt offered (interrupt not advertised on H2!)
    hosts.set_tier_ceiling(H2, 2, actor=core.HUMAN)
    esc_blk2 = f"esc-blk2-{RUN}"
    hosts.host_escalate(H2, **sample_blocked(esc_blk2, agent="scribe2"))
    blk2_listed = [e for e in hosts.list_escalations(host=H2) if e["escalation_id"] == esc_blk2]
    check("generic blocked card at ceiling 2 offers only advertised actions + ignore",
          len(blk2_listed) == 1
          and [o["id"] for o in blk2_listed[0]["offered_options"]] == ["wake", "prompt", "ignore"]
          and blk2_listed[0]["withheld_by_ceiling"] is False,
          blk2_listed)

    expect_host_error(
        "generic blocked card 'prompt' without --text is refused",
        lambda: answer(esc_blk2, option="prompt"),
        code="bad_request",
    )
    expect_host_error(
        "generic blocked card 'interrupt' not advertised on H2 is refused with unsupported_action",
        lambda: answer(esc_blk2, option="interrupt"),
        code="unsupported_action",
    )
    esc_omit_blk = f"esc-omitblk-{RUN}"
    hosts.host_escalate(
        H2, escalation_id=esc_omit_blk, agent="omit-ag", kind="blocked",
        text="waiting", v=1,
        options=[{"id": "wake", "label": "Wake agent"}, {"id": "ignore", "label": "Ignore"}],
    )
    with hosts._con() as con:
        omit_opts = json.loads(con.execute(
            "SELECT options FROM host_escalations WHERE host=? AND escalation_id=?",
            (H2, esc_omit_blk)).fetchone()["options"])
    check("omitted risk on a generic blocked option stays normal",
          all(o["risk"] == "normal" for o in omit_opts), omit_opts)
    ans_omit = answer(esc_omit_blk, option="wake")
    check("generic blocked wake with omitted risk queues without standing-permission confirmation",
          ans_omit["action"] == "agent.wake" and ans_omit["command"]["tier"] == 2
          and ans_omit["command"]["args"] == {"agent": "omit-ag"},
          ans_omit)
    hosts.cancel_command(ans_omit["command"]["id"], actor=core.HUMAN)

    ans_prompt = answer(esc_blk2, option="prompt", text="Continue with step 2.")
    check("generic blocked card 'prompt' queues real agent.prompt (tier 2) with escalation_id",
          ans_prompt["action"] == "agent.prompt"
          and ans_prompt["command"]["tier"] == 2
          and ans_prompt["command"]["args"] == {"agent": "scribe2", "text": "Continue with step 2."}
          and ans_prompt["command"]["escalation_id"] == esc_blk2,
          ans_prompt)
    f_h2 = await hosts.host_fetch(H2, wait_seconds=0, v=1)
    hosts.host_result(H2, id=f_h2["commands"][0]["id"], outcome="applied", v=1)
    with hosts._con() as con:
        blk2_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H2, esc_blk2)).fetchone()
    check("applied mapped command closes generic blocked escalation",
          blk2_row["closed_at"] is not None and blk2_row["close_reason"] == "answered",
          dict(blk2_row))

    # --- 8. Ambiguous escalation_id across hosts & invite revoke/re-invite/forget
    esc_dup = f"esc-shared-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_dup, agent="a1"))
    hosts.host_escalate(H3, **sample_question(esc_dup, agent="a3"))
    expect_host_error(
        "ambiguous escalation_id across hosts requires --host",
        lambda: answer(esc_dup, option="yes"),
        code="bad_request",
    )
    ans_h3 = answer(esc_dup, host=H3, option="yes")
    check("passing host resolves ambiguous escalation_id",
          ans_h3["host"] == H3 and ans_h3["command"]["host"] == H3, ans_h3)

    # Stale invite_hash counts as closed (takes no answer, suppresses no alerts)
    esc_stale = f"esc-stale-{RUN}"
    hosts.host_escalate(H3, **sample_question(esc_stale, agent="stale-ag"))
    with hosts._con() as con:
        con.execute(
            "UPDATE host_escalations SET invite_hash='old_hash_from_rollback' "
            "WHERE host=? AND escalation_id=?", (H3, esc_stale))
    expect_host_error(
        "escalation with mismatched invite_hash refuses answer with stale_escalation",
        lambda: answer(esc_stale, host=H3, option="yes"),
        code="stale_escalation",
    )
    before_stale_hb = len(alerts_bodies())
    hosts.host_heartbeat(H3, v=1, agents=[
        {"agent": "stale-ag", "harness": "claude-code", "state": "blocked"},
    ])
    stale_hb_alerts = alerts_bodies()[before_stale_hb:]
    check("escalation with mismatched invite_hash does not suppress newly-blocked alert",
          any("stale-ag" in a and "is blocked" in a for a in stale_hb_alerts), stale_hb_alerts)

    # Revoke closes open escalations and audits escalation_closed
    esc_rev = f"esc-rev-{RUN}"
    hosts.host_escalate(H3, **sample_question(esc_rev, agent="rev-ag"))
    hosts.unmark_host_invite(H3)
    with hosts._con() as con:
        rev_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H3, esc_rev)).fetchone()
    check("revoke closes open escalations (reason=invite_revoked)",
          rev_row["closed_at"] is not None and rev_row["close_reason"] == "invite_revoked",
          dict(rev_row))
    check("audit_log records escalation_closed on revoke",
          any(r["action"] == "escalation_closed" and esc_rev in r["detail"]
              for r in hosts.list_audit(50)))

    # Re-invite closes open escalations (reason=invite_replaced)
    core.create_invite(H3)
    hosts.mark_host_invite(H3)
    hosts.host_register(H3, v=1, name=H3, os="linux", host_agent="0.4.0",
                        drivers=["herdr"], actions=ALL_ACTIONS)
    esc_reinv = f"esc-reinv-{RUN}"
    hosts.host_escalate(H3, **sample_question(esc_reinv, agent="reinv-ag"))
    core.create_invite(H3)
    hosts.mark_host_invite(H3)
    with hosts._con() as con:
        reinv_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H3, esc_reinv)).fetchone()
    check("re-invite closes open escalations (reason=invite_replaced)",
          reinv_row["closed_at"] is not None and reinv_row["close_reason"] == "invite_replaced",
          dict(reinv_row))

    # Forget closes open escalations (reason=host_forgotten)
    esc_fgt = f"esc-fgt-{RUN}"
    hosts.host_escalate(H3, **sample_question(esc_fgt, agent="fgt-ag"))
    hosts.forget_host(H3)
    with hosts._con() as con:
        fgt_row = con.execute(
            "SELECT closed_at, close_reason FROM host_escalations "
            "WHERE host=? AND escalation_id=?", (H3, esc_fgt)).fetchone()
    check("forget_host closes open escalations (reason=host_forgotten)",
          fgt_row["closed_at"] is not None and fgt_row["close_reason"] == "host_forgotten",
          dict(fgt_row))

    # --- 8b. A schema-2 forget can drop the hosts row and leave the invite.
    # Those cards are not open: they are not listed, take no answer, and do not
    # suppress alerts. A missing invite is the same. A current card is unchanged.
    Hg, Hi, Hl = f"esc-or-gone-{RUN}", f"esc-or-inv-{RUN}", f"esc-or-live-{RUN}"
    setup_host(Hg, ALL_ACTIONS)
    setup_host(Hi, ALL_ACTIONS)
    setup_host(Hl, ALL_ACTIONS)
    esc_g, esc_i, esc_l = f"esc-gone-{RUN}", f"esc-inv-{RUN}", f"esc-live-{RUN}"
    hosts.host_escalate(Hg, **sample_question(esc_g, agent="gone-ag"))
    hosts.host_escalate(Hi, **sample_question(esc_i, agent="inv-ag"))
    hosts.host_escalate(Hl, **sample_question(esc_l, agent="live-ag"))
    with hosts._con() as con:
        con.execute("DELETE FROM hosts WHERE name=?", (Hg,))
    core.revoke_invite(Hi)

    open_ids = {e["escalation_id"] for e in hosts.list_escalations()}
    check("list_escalations omits a card whose hosts row is gone",
          esc_g not in open_ids, open_ids)
    check("list_escalations omits a card whose invite is gone",
          esc_i not in open_ids, open_ids)
    check("list_escalations still includes a card on the current invite",
          esc_l in open_ids, open_ids)
    gone_rows = hosts.list_escalations(host=Hg, include_closed=True)
    check("a card whose hosts row is gone is not open (host_forgotten)",
          len(gone_rows) == 1 and gone_rows[0]["open"] is False
          and gone_rows[0]["close_reason"] == "host_forgotten"
          and gone_rows[0]["closed_at"] is None,
          gone_rows)
    inv_rows = hosts.list_escalations(host=Hi, include_closed=True)
    check("a card whose invite is gone is not open (invite_revoked)",
          len(inv_rows) == 1 and inv_rows[0]["open"] is False
          and inv_rows[0]["close_reason"] == "invite_revoked",
          inv_rows)
    expect_host_error(
        "answering a card whose hosts row is gone returns stale_escalation",
        lambda: answer(esc_g, host=Hg, option="yes"),
        code="stale_escalation",
    )
    expect_host_error(
        "answering a card whose invite is gone returns stale_escalation",
        lambda: answer(esc_i, host=Hi, option="yes"),
        code="stale_escalation",
    )
    before_inv_hb = len(alerts_bodies())
    hosts.host_heartbeat(Hi, v=1, agents=[
        {"agent": "inv-ag", "harness": "claude-code", "state": "blocked"},
    ])
    inv_hb = alerts_bodies()[before_inv_hb:]
    check("a card whose invite is gone does not suppress the newly-blocked alert",
          any("inv-ag" in a and "is blocked" in a for a in inv_hb), inv_hb)
    before_live_hb = len(alerts_bodies())
    hosts.host_heartbeat(Hl, v=1, agents=[
        {"agent": "live-ag", "harness": "claude-code", "state": "blocked"},
    ])
    live_hb = alerts_bodies()[before_live_hb:]
    check("a card on the current invite still suppresses the newly-blocked alert",
          not any("live-ag" in a and "is blocked" in a for a in live_hb), live_hb)
    for name in (Hg, Hi, Hl):
        hosts.forget_host(name)

    # --- 9. CLI end-to-end: relay escalations and relay answer
    esc_cli = f"esc-cli-{RUN}"
    hosts.host_escalate(H1, **sample_question(esc_cli, agent="cli-ag"))
    r_list = cli("escalations", "--host", H1)
    check("CLI relay escalations lists open card with standing-permission marker",
          r_list.returncode == 0 and esc_cli in r_list.stdout
          and "[standing-permission]" in r_list.stdout,
          (r_list.returncode, r_list.stdout, r_list.stderr))

    r_fail = cli("answer", esc_cli, "always")
    check("CLI relay answer refuses standing-permission without flag",
          r_fail.returncode != 0 and "--confirm-standing-permission" in r_fail.stderr,
          (r_fail.returncode, r_fail.stderr))

    r_both = cli("answer", esc_cli, "yes", "--text", "and also this")
    check("CLI relay answer refuses a question option together with --text",
          r_both.returncode != 0 and "Pass either an option or --text" in r_both.stderr,
          (r_both.returncode, r_both.stderr, r_both.stdout))

    r_ok = cli("answer", esc_cli, "--option", "always", "--confirm-standing-permission")
    check("CLI relay answer succeeds with --option and --confirm-standing-permission",
          r_ok.returncode == 0 and "Queued cmd_" in r_ok.stdout and "agent.answer" in r_ok.stdout,
          (r_ok.returncode, r_ok.stdout, r_ok.stderr))

    esc_cli_blk = f"esc-cliblk-{RUN}"
    hosts.host_escalate(H1, **sample_blocked(esc_cli_blk, agent="cli-blk"))
    r_blk_list = cli("escalations", "--host", H1)
    check("CLI relay escalations shows withheld-by-ceiling note for generic blocked card at ceiling 1",
          r_blk_list.returncode == 0 and esc_cli_blk in r_blk_list.stdout
          and f"relay host-ceiling {H1} 2" in r_blk_list.stdout,
          (r_blk_list.returncode, r_blk_list.stdout))

    r_ign = cli("answer", esc_cli_blk, "ignore")
    check("CLI relay answer <id> ignore closes generic blocked card",
          r_ign.returncode == 0 and "Ignored escalation" in r_ign.stdout,
          (r_ign.returncode, r_ign.stdout, r_ign.stderr))

    r_all = cli("escalations", "--host", H1, "--all")
    check("CLI relay escalations --all shows closed cards",
          r_all.returncode == 0 and esc_cli_blk in r_all.stdout and "closed(ignored)" in r_all.stdout,
          (r_all.returncode, r_all.stdout))

    if failures:
        print(f"\n{failures} failure(s)")
        sys.exit(1)
    print("\nALL PASSED")


if __name__ == "__main__":
    asyncio.run(main())
