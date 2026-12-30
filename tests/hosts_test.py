"""Check the control-plane hub side (v1, and v0 still accepted): hosts, heartbeats, alerts, audit log.

  RELAY_DB=<same db as the relay> python tests/hosts_test.py [http://127.0.0.1:8765]

Works against a local or --public relay. Creates throwaway host invites in the
relay's database and removes them at the end, so run it against a test relay.
"""
import asyncio
import json
import sys
import urllib.error
import urllib.request
import uuid

from mcp.client.client import Client

sys.path.insert(0, ".")
from agent_relay import core, hosts  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RUN = uuid.uuid4().hex[:6]
H1, H2, AGENT = f"host-a-{RUN}", f"host-b-{RUN}", f"plain-agent-{RUN}"
H3, H4 = f"host-c-{RUN}", f"host-d-{RUN}"  # v1 host; invited but never registered


def http(path, body=None, headers=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(BASE + path, data, h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def data(result):
    sc = getattr(result, "structured_content", None)
    if sc:
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        check.failed = True
check.failed = False


def host(name):
    return next((h for h in hosts.list_hosts() if h["name"] == name), None)


def alerts_about(name):
    return [m["body"] for m in core.read_thread(hosts.ALERT_THREAD, 500) if name in m["body"]]


async def main():
    t1 = core.create_invite(H1)
    hosts.mark_host_invite(H1)
    t2 = core.create_invite(H2)
    hosts.mark_host_invite(H2)
    ta = core.create_invite(AGENT)  # an ordinary agent invite
    t3 = core.create_invite(H3)
    hosts.mark_host_invite(H3)
    t4 = core.create_invite(H4)
    hosts.mark_host_invite(H4)

    # --- who may act as a host
    code, r = http("/api/host_register", {"host": H1})
    check("no invite: can't register a host (401)", code == 401, (code, r))
    code, r = http(f"/a/{ta}/api/host_register", {})
    check("agent invite can't pose as a host (403, so host agents exit 77)",
          code == 403 and "host invite" in r["error"], (code, r))
    code, r = http(f"/a/{t1}/api/host_register", {"host": H2})
    check("host can't register under another host's name", code == 403, (code, r))
    code, r = http(f"/a/{t1}/api/host_register", {"v": 99})
    check("unknown protocol version refused with unsupported_version and our versions",
          code == 400 and r["error"]["code"] == "unsupported_version"
          and r["error"]["versions"] == [0, 1], (code, r))

    # --- refused host calls land in the audit log
    refused = {(e["actor"], e["action"], e["target"]) for e in hosts.list_audit(1000)
               if e["result"] == "refused" and RUN in (e["actor"] + e["target"])}
    check("refusal audited: agent invite posing as a host",
          (AGENT, "host_register", AGENT) in refused, refused)
    check("refusal audited: host reporting under another name",
          (H1, "host_register", H2) in refused, refused)
    check("refusal audited: unsupported version", (H1, "host_register", H1) in refused, refused)

    def gate_refusals():
        return sum(1 for e in hosts.list_audit(1000) if e["result"] == "refused"
                   and e["actor"] == "unverified" and e["action"] == "host_heartbeat")
    before = gate_refusals()
    code, _ = http("/a/bogus-secret-for-test-" + RUN + "/api/host_heartbeat", {"agents": []})
    check("refusal audited: unknown invite at the door",
          code == 401 and gate_refusals() == before + 1, (code, gate_refusals(), before))
    code, _ = http("/a/bogus-secret-for-test-" + RUN + "/api/list_agents", {})
    check("non-host refusals don't flood the audit log", gate_refusals() == before + 1)
    bogus = {"Authorization": "Bearer bogus-token-for-test-" + RUN}
    code, r = http("/api/host_heartbeat", {"agents": []}, headers=bogus)
    check("unknown Bearer token refused with 401 (same as a bad URL secret)",
          code == 401 and r["error"]["code"] == "unauthorized"
          and "token" in r["error"]["message"], (code, r))
    check("refusal audited: unknown Bearer token at the door", gate_refusals() == before + 2,
          (gate_refusals(), before))
    code, r = http("/api/list_agents", {}, headers=bogus)
    check("unknown Bearer token refused on agent calls too", code == 401, (code, r))

    # --- register + heartbeat over REST
    code, r = http(f"/a/{t1}/api/host_register", {"platform": "windows", "agent_version": "0.0.1"})
    check("host registers with its invite",
          code == 200 and r["registered"] == H1 and r["heartbeat_every_seconds"] > 0, (code, r))
    code, r = http(f"/a/{t1}/api/host_heartbeat", {"agents": [
        {"agent": "claude-code", "harness": "claude-code", "state": "working"},
        {"agent": "hermes", "harness": "hermes", "state": "standby"}]})
    check("heartbeat accepted", code == 200 and r["ok"], (code, r))
    h = host(H1)
    states = {a["agent"]: a["state"] for a in h["agents"]} if h else {}
    check("status view shows host up with its agents",
          h and h["status"] == "up" and states == {"claude-code": "working", "hermes": "standby"},
          h)
    code, r = http(f"/a/{t1}/api/host_heartbeat", {"agents": [{"agent": "x", "state": "napping"}]})
    check("unknown agent state refused", code == 400 and "state" in r["error"], (code, r))
    code, r = http(f"/a/{t1}/api/host_heartbeat", {"agents": "nope"})
    check("agents must be a list", code == 400, (code, r))
    code, r = http(f"/a/{t1}/api/host_heartbeat", {"agents": [
        {"agent": "hermes", "state": "working"}, {"agent": "hermes", "state": "idle"}]})
    check("same agent twice in one heartbeat refused clearly",
          code == 400 and "twice" in r["error"], (code, r))
    check("refused heartbeat leaves the last good report in place",
          {a["agent"] for a in host(H1)["agents"]} == {"claude-code", "hermes"}, host(H1))
    code, r = http(f"/a/{t1}/api/host_heartbeat", {
        "agents": [{"agent": "claude-code", "state": "working"},
                   {"agent": "hermes", "state": "standby"}],
        "some_future_field": {"x": 1}})
    check("host calls ignore unknown fields (REST)", code == 200 and r["ok"], (code, r))
    code, r = http(f"/a/{ta}/api/list_agents", {"some_future_field": 1})
    check("agent calls still refuse unknown fields", code == 400 and "bad arguments" in r["error"],
          (code, r))

    # --- alerts on agent changes
    http(f"/a/{t1}/api/host_heartbeat", {"agents": [
        {"agent": "claude-code", "harness": "claude-code", "state": "blocked",
         "detail": "approval needed"},
        {"agent": "hermes", "harness": "hermes", "state": "dropped"}]})
    got = alerts_about(H1)
    check("alert when an agent drops off", any("hermes" in a and "dropped" in a for a in got), got)
    check("alert when an agent is blocked", any("claude-code" in a and "blocked" in a for a in got),
          got)
    http(f"/a/{t1}/api/host_heartbeat", {"agents": [
        {"agent": "claude-code", "state": "blocked"}, {"agent": "hermes", "state": "dropped"}]})
    check("no repeat alerts while the state stays the same", len(alerts_about(H1)) == len(got),
          alerts_about(H1))
    http(f"/a/{t1}/api/host_heartbeat", {"agents": [{"agent": "claude-code", "state": "working"}]})
    check("heartbeat list replaces the old one",
          [a["agent"] for a in host(H1)["agents"]] == ["claude-code"], host(H1))

    # --- protocol v1 (spec #6, plan #13)
    v1 = {"v": 1, "name": H3, "os": "linux", "host_agent": "0.2.0",
          "drivers": ["herdr", "headless"], "actions": ["status.get", "agent.wake"]}
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "name": ""})
    check("v1: register without a name is a structured bad_request",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "name": H1})
    check("v1: name that isn't the invite's is refused 403 unauthorized",
          code == 403 and r["error"]["code"] == "unauthorized", (code, r))
    check("v1: name mismatch is audited",
          any(e["actor"] == H3 and e["action"] == "host_register" and e["result"] == "refused"
              and H1 in e["detail"] for e in hosts.list_audit(1000)))
    code, r = http(f"/a/{ta}/api/host_register", {**v1, "name": AGENT})
    check("v1: agent invite refused 403 with a structured error",
          code == 403 and r["error"]["code"] == "unauthorized", (code, r))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "drivers": "herdr"})
    check("v1: drivers must be a list", code == 400 and r["error"]["code"] == "bad_request",
          (code, r))
    code, r = http(f"/a/{t3}/api/host_register", v1)
    check("v1: register reply is v1 with tier_ceiling 1 and versions [0, 1]",
          code == 200 and r["v"] == 1 and r["registered"] == H3 and r["tier_ceiling"] == 1
          and r["versions"] == [0, 1] and r["heartbeat_every_seconds"] > 0, (code, r))
    h = host(H3)
    check("v1: os, host_agent, drivers and actions stored",
          h and h["platform"] == "linux" and h["agent_version"] == "0.2.0"
          and h["drivers"] == ["herdr", "headless"] and h["actions"] == v1["actions"]
          and h["tier_ceiling"] == 1, h)
    code, r = http(f"/a/{t1}/api/host_register", {"v": 0, "platform": "windows"})
    check("v0: register reply keeps the v0 shape",
          code == 200 and r["v"] == 0 and "tier_ceiling" not in r and "versions" not in r,
          (code, r))

    # --- labels: kept on omit, replaced when sent, {} clears; only known keys
    check("v1: no labels sent, none stored", host(H3)["labels"] == {}, host(H3))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {
        "node": "n1.example.lan", "namespace": "dev", "workload": "agents", "zone": "x"}})
    check("labels: stored, unknown keys ignored",
          code == 200 and host(H3)["labels"] == {"node": "n1.example.lan",
                                                  "namespace": "dev", "workload": "agents"},
          (code, r, host(H3)))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": ["node"]})
    check("labels: must be an object", code == 400 and r["error"]["code"] == "bad_request",
          (code, r))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {"node": 7}})
    check("labels: values must be strings",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {"node": "n" * 254}})
    check("labels: a value over 253 characters is refused, not cut",
          code == 400 and r["error"]["code"] == "bad_request" and "253" in r["error"]["message"],
          (code, r))
    check("labels: a refused register leaves the stored labels alone",
          host(H3)["labels"]["node"] == "n1.example.lan", host(H3))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {"node": "n" * 253}})
    check("labels: 253 characters is accepted",
          code == 200 and host(H3)["labels"] == {"node": "n" * 253}, (code, r))
    code, r = http(f"/a/{t3}/api/host_register", v1)
    check("labels: a re-register that leaves labels out keeps them",
          code == 200 and host(H3)["labels"] == {"node": "n" * 253}, (code, host(H3)))
    code, r = http(f"/a/{t3}/api/host_register", {"v": 0, "platform": "linux"})
    check("labels: a v0 re-register keeps them too",
          code == 200 and host(H3)["labels"] == {"node": "n" * 253}, (code, host(H3)))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {"zone": "x"}})
    check("labels: only unknown keys keep them (only {} clears)",
          code == 200 and host(H3)["labels"] == {"node": "n" * 253}, (code, host(H3)))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {}})
    check("labels: {} clears them", code == 200 and host(H3)["labels"] == {}, (code, host(H3)))
    code, r = http(f"/a/{t3}/api/host_register", {**v1, "labels": {"node": "n1"}})
    check("labels: audited with the register",
          any(e["actor"] == H3 and e["action"] == "host_register" and e["result"] == "ok"
              and 'labels={"node": "n1"}' in e["detail"] for e in hosts.list_audit(1000)))
    code, r = http(f"/a/{t3}/api/host_register", v1)  # put H3 back as the tests below expect

    code, r = http(f"/a/{t3}/api/host_heartbeat", {"v": 1, "agents": [
        {"agent": "reviewer", "harness": "claude-code", "state": "working",
         "accepts_mid_turn_input": True},
        {"agent": "scribe", "harness": "hermes", "state": "standby"}]})
    check("v1: heartbeat reply is v1", code == 200 and r["v"] == 1 and r["ok"], (code, r))
    first = {a["agent"]: a for a in host(H3)["agents"]}
    check("v1: since set by the hub, accepts_mid_turn_input kept (null when not sent)",
          first["reviewer"]["since"] and first["reviewer"]["accepts_mid_turn_input"] is True
          and first["scribe"]["accepts_mid_turn_input"] is None, first)
    check("host-reported agents carry source 'host'",
          all(a["source"] == "host" for a in first.values()), first)
    await asyncio.sleep(1.2)  # the hub's clock has one-second resolution
    http(f"/a/{t3}/api/host_heartbeat", {"v": 1, "agents": [
        {"agent": "reviewer", "harness": "claude-code", "state": "working"},
        {"agent": "scribe", "harness": "hermes", "state": "working"}]})
    second = {a["agent"]: a for a in host(H3)["agents"]}
    check("since carried over while the state holds",
          second["reviewer"]["since"] == first["reviewer"]["since"], (first, second))
    check("since reset when the state changes",
          second["scribe"]["since"] > first["scribe"]["since"], (first, second))
    code, r = http(f"/a/{t3}/api/host_heartbeat", {"v": 1, "agents": [
        {"agent": "reviewer", "state": "working", "accepts_mid_turn_input": "yes"}]})
    check("v1: accepts_mid_turn_input must be a bool",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    code, r = http(f"/a/{t3}/api/host_heartbeat", {"v": 1, "agents": "nope"})
    check("v1: heartbeat errors are structured",
          code == 400 and r["error"]["code"] == "bad_request", (code, r))
    code, r = http(f"/a/{t4}/api/host_heartbeat", {"v": 1, "agents": []})
    check("v1: heartbeat before register is unknown_host",
          code == 400 and r["error"]["code"] == "unknown_host", (code, r))
    code, r = http(f"/a/{t4}/api/host_heartbeat", {"v": 0, "agents": []})
    check("v0: heartbeat before register keeps the flat 'not registered' text",
          code == 400 and "not registered" in r["error"], (code, r))

    core.register(AGENT, "test agent", "curl")
    status = {(r["agent"], r["source"]) for r in hosts.list_status()}
    check("unified status lists host-reported and direct agents with their source",
          {("reviewer", "host"), (AGENT, "direct")} <= status, status)
    code, r = http(f"/a/{ta}/api/list_status", {})
    check("list_status over REST", code == 200 and any(x["agent"] == AGENT for x in r),
          (code, r))
    classes = {(e["actor"], e["actor_class"]) for e in hosts.list_audit(1000)
               if RUN in e["actor"]}
    check("audit rows carry the actor's identity class",
          {(H3, "host"), (AGENT, "agent")} <= classes, classes)

    # --- the same over MCP
    async with Client(f"{BASE}/a/{ta}/mcp") as c:
        r = data(await c.call_tool("host_heartbeat", {"agents": []}))
        check("MCP: agent invite can't heartbeat as a host", "error" in r, r)
    check("refusal audited over MCP too",
          any(e["actor"] == AGENT and e["action"] == "host_heartbeat" and e["result"] == "refused"
              for e in hosts.list_audit(1000)))
    async with Client(f"{BASE}/a/{t2}/mcp") as c:
        r = data(await c.call_tool("host_register", {"v": 1, "name": H1}))
        check("MCP: v1 name mismatch is a structured unauthorized error",
              r.get("error", {}).get("code") == "unauthorized", r)
        r = data(await c.call_tool("host_register", {"platform": "linux"}))
        check("MCP host_register with invite", r.get("registered") == H2, r)
        r = data(await c.call_tool("host_heartbeat", {"agents": [
            {"agent": "grok-build", "harness": "grok", "state": "idle"}]}))
        check("MCP host_heartbeat", r.get("ok") is True, r)
        r = data(await c.call_tool("host_heartbeat", {
            "agents": [{"agent": "grok-build", "harness": "grok", "state": "idle"}],
            "some_future_field": "x"}))
        check("host calls ignore unknown fields (MCP)", r.get("ok") is True, r)
        listed = {h["name"] for h in data(await c.call_tool("list_hosts", {}))}
        check("MCP list_hosts shows both hosts", {H1, H2} <= listed, listed)

    # --- drop-off detection (the server's watchdog runs this every 15 s)
    old = "2000-01-01T00:00:00+00:00"
    with core._db() as con:
        con.execute("UPDATE hosts SET last_seen=? WHERE name=?", (old, H2))
    before = len(alerts_about(H2))
    hosts.check_dropoffs()  # the server's own watchdog may get there first; either is fine
    check("silent host marked down", host(H2)["status"] == "down", host(H2))
    check("human alerted once about the silent host", len(alerts_about(H2)) == before + 1,
          alerts_about(H2))
    check("healthy host stays up", host(H1)["status"] == "up", host(H1))
    hosts.check_dropoffs()
    check("no repeat alert on the next check", len(alerts_about(H2)) == before + 1,
          alerts_about(H2))
    http(f"/a/{t2}/api/host_heartbeat", {"agents": []})
    check("host comes back up on its next heartbeat", host(H2)["status"] == "up", host(H2))
    check("human told it's back", any("back" in a for a in alerts_about(H2)), alerts_about(H2))

    # --- a host whose heartbeats are refused is told apart from a silent one
    code, _ = http(f"/a/{t2}/api/host_heartbeat", {"agents": [
        {"agent": "dup", "state": "idle"}, {"agent": "dup", "state": "idle"}]})
    before = len(alerts_about(H2))
    with core._db() as con:
        con.execute("UPDATE hosts SET last_seen=? WHERE name=?", (old, H2))
    hosts.check_dropoffs()  # the server's watchdog may get there first; either is fine
    new = alerts_about(H2)[before:]
    check("refused heartbeats: host still marked down", host(H2)["status"] == "down", host(H2))
    check("refused heartbeats: alert says refused, with the reason",
          code == 400 and len(new) == 1 and "refused" in new[0] and "twice" in new[0], new)
    http(f"/a/{t2}/api/host_heartbeat", {"agents": []})
    check("host back up once a heartbeat is accepted", host(H2)["status"] == "up", host(H2))

    # --- audit log
    audit = [e for e in hosts.list_audit(1000) if RUN in e["target"]]
    actions = {(e["action"], e["target"]) for e in audit}
    check("audit log records registrations and drop-offs",
          {("host_register", H1), ("host_register", H2), ("host_marked_down", H2)} <= actions,
          actions)
    check("audit entries carry a tier", all(e["tier"] in hosts.TIERS for e in audit), audit)

    # --- forgetting a host cuts it off (and cleans up)
    for name in (H3, H4):
        hosts.forget_host(name)
    for name in (H1, H2):
        check(f"forget-host works ({name[:6]})", hosts.forget_host(name)["forgotten"])
    check("forgotten hosts leave the status view", not host(H1) and not host(H2))
    check("forgotten hosts lose their host invite",
          not hosts.is_host_invite(H1) and not hosts.is_host_invite(H2))
    code, _ = http(f"/a/{t1}/api/host_register", {})
    check("forgotten host can't re-register with its old secret", code == 401, code)
    check("forgetting is audited",
          any(e["action"] == "forget_host" and e["target"] == H1 for e in hosts.list_audit(1000)))
    core.revoke_invite(AGENT)

    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


asyncio.run(main())
