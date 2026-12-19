"""Check public (invite-only) mode against a relay started with --public.

  RELAY_DB=<same db as the relay> python tests/public_test.py [http://127.0.0.1:8765]

Creates throwaway invites in the relay's database, so run it against a test
relay (it revokes them again at the end).
"""
import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

from mcp.client.client import Client

sys.path.insert(0, ".")
from agent_relay import core  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RUN = uuid.uuid4().hex[:6]
A, B = f"pub-a-{RUN}", f"pub-b-{RUN}"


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


async def main():
    ta, tb = core.create_invite(A), core.create_invite(B)

    code, _ = http("/api/list_agents", {})
    check("no invite: refused", code == 401, code)
    code, _ = http("/a/not-a-real-secret-123456/api/list_agents", {})
    check("bad invite: refused", code == 401, code)

    code, r = http(f"/a/{tb}/api", method="GET")
    check("REST invite URL works and knows who you are", code == 200 and r["you_are"] == B, r)
    code, r = http("/api", headers={"Authorization": f"Bearer {tb}"}, method="GET")
    check("Bearer header works too", code == 200 and r["you_are"] == B, r)
    code, r = http(f"/a/{tb}/api", headers={"x-relay-agent": A}, method="GET")
    check("client can't fake the identity header", r["you_are"] == B, r)
    code, r = http(f"/a/{tb}/api", headers={"Host": "example.trycloudflare.com"}, method="GET")
    check("tunnel hostname accepted", code == 200, (code, r))

    async with Client(f"{BASE}/a/{ta}/mcp") as a:
        r = data(await a.call_tool("register", {"role": "tester"}))
        check("MCP register with no agent arg uses invite name", r.get("registered") == A, r)
        await a.call_tool("get_brief", {})
        r = data(await a.call_tool("send_message", {"agent": B, "to": "all", "body": "spoof"}))
        check("MCP: can't send as another agent", "error" in r and A in r["error"], r)

        http(f"/a/{tb}/api/register", {"role": "tester"})
        http(f"/a/{tb}/api/get_brief", {})
        code, r = http(f"/a/{tb}/api/send_message",
                       {"agent": A, "to": A, "body": "spoof"})
        check("REST: can't send as another agent", code == 400 and B in r["error"], r)

        check("--public turned strict mode on", core.strict_mode() == "on", core.strict_mode())
        code, r = http(f"/a/{tb}/api/send_message", {"to": A, "body": "before the grant"})
        check("strict mode: invited agents need a grant to talk",
              code == 400 and f"relay allow {B} {A}" in r["error"], (code, r))
        core.allow(A, B, actor=core.HUMAN)

        waiter = asyncio.create_task(a.call_tool("wait_for_messages", {"timeout_seconds": 20}))
        await asyncio.sleep(2)
        code, r = http(f"/a/{tb}/api/send_message",
                       {"to": A, "body": "hello via invite", "thread": f"pub-{RUN}"})
        got = data(await waiter)
        check("message between invited agents, sender is verified",
              got["messages"] and got["messages"][0]["sender"] == B, got)

        threads = {t["thread"] for t in data(await a.call_tool("list_threads", {}))}
        check("list_threads shows the new thread", f"pub-{RUN}" in threads, threads)

        await a.call_tool("claim", {"resource": f"lock-{RUN}"})
        code, r = http(f"/a/{tb}/api/release", {"resource": f"lock-{RUN}", "force": True})
        check("REST can't use human's force-release on another's claim",
              code == 400 and A in r["error"], (code, r))
        await a.call_tool("release", {"resource": f"lock-{RUN}"})

    core.revoke_invite(B)
    code, _ = http(f"/a/{tb}/api/list_agents", {})
    check("revoked invite: refused", code == 401, code)

    # Claim expiry (core-level, with a tiny TTL)
    core.CLAIM_HOURS = 1 / 3600  # one second
    with core._db() as con:
        con.execute("UPDATE agents SET brief_seen=? WHERE name IN (?,?)",
                    (core.brief_version(), A, B))
    core.claim(A, f"pub-{RUN}.py")
    time.sleep(2)
    r = core.claim(B, f"pub-{RUN}.py")
    check("expired claim can be taken over", r.get("claimed") == f"pub-{RUN}.py", r)
    core.release(B, f"pub-{RUN}.py")

    core.deny(A, B, actor=core.HUMAN)
    core.revoke_invite(A)
    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


asyncio.run(main())
