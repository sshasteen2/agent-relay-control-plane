"""End-to-end check against a running relay: two MCP agents + one REST agent.

  python tests/smoke_test.py [http://127.0.0.1:8765]

Uses throwaway agent names and cleans up its claim, so it's safe to run
against a relay your real agents are using.
"""
import asyncio
import json
import sys
import urllib.error
import urllib.request
import uuid

from mcp.client.client import Client

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RUN = uuid.uuid4().hex[:6]
A, B, C = f"test-a-{RUN}", f"test-b-{RUN}", f"test-c-{RUN}"
FILE, THREAD = f"test-{RUN}/api.py", f"test-{RUN}"


def data(result):
    """Pull the tool's return value out of a CallToolResult."""
    if getattr(result, "structured_content", None):
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(result.content[0].text)


def rest(tool, **args):
    req = urllib.request.Request(f"{BASE}/api/{tool}", json.dumps(args).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        check.failed = True
check.failed = False


async def main():
    async with Client(f"{BASE}/mcp") as a, Client(f"{BASE}/mcp") as b:
        call_a = lambda t, **k: a.call_tool(t, k)
        call_b = lambda t, **k: b.call_tool(t, k)

        names = {t.name for t in (await a.list_tools()).tools}
        check("tools listed", {"register", "send_message", "wait_for_messages"} <= names, names)

        await call_a("register", agent=A, role="backend", harness="test")
        await call_b("register", agent=B, role="frontend", harness="test")

        r = data(await call_a("send_message", agent=A, to=B, body="hi"))
        check("gate: must read brief before sending", "error" in r, r)

        await call_a("get_brief", agent=A)
        await call_b("get_brief", agent=B)

        # B waits while A sends: the live back-and-forth case.
        waiter = asyncio.create_task(call_b("wait_for_messages", agent=B,
                                            timeout_seconds=20))
        await asyncio.sleep(2)
        await call_a("send_message", agent=A, to=B, body="API is at /v1/items",
                     thread=THREAD)
        got = data(await waiter)
        check("wait_for_messages receives live message",
              got["messages"] and got["messages"][0]["body"] == "API is at /v1/items", got)

        r = data(await call_b("read_messages", agent=B))
        check("message marked read", r["messages"] == [], r)

        await call_a("claim", agent=A, resource=FILE, note="refactor")
        r = data(await call_b("claim", agent=B, resource=FILE))
        check("claim conflict blocked", "error" in r and A in r["error"], r)
        await call_a("release", agent=A, resource=FILE)
        r = data(await call_b("claim", agent=B, resource=FILE))
        check("claim after release", r.get("claimed") == FILE, r)
        await call_b("release", agent=B, resource=FILE)

        await call_a("log_event", agent=A, kind="lesson",
                     summary=f"Test lesson {RUN}", task=THREAD)
        r = data(await call_a("log_event", agent=A, kind="bogus", summary="x"))
        check("invalid event kind rejected", "error" in r, r)

        # REST agent (e.g. something without MCP)
        rest("register", agent=C, role="librarian")
        rest("get_brief", agent=C)
        rest("send_message", agent=C, to=A, body="EOD digest at 6pm")
        r = data(await call_a("read_messages", agent=A))
        check("REST agent's message reaches MCP agent",
              any(m["sender"] == C for m in r["messages"]), r)

        # Standby over REST: C waits, shows as on standby, a message wakes it.
        waiter = asyncio.create_task(asyncio.to_thread(
            rest, "wait_for_messages", agent=C, timeout_seconds=20))
        await asyncio.sleep(2)
        standby = {x["name"]: x["on_standby_since"] for x in rest("list_agents")}
        check("waiting agent shows as on standby", standby.get(C), standby)
        await call_a("send_message", agent=A, to=C, body="wake up")
        got = await waiter
        check("REST wait wakes on message, with standby hint",
              got["messages"] and got["messages"][0]["body"] == "wake up"
              and "wait_for_messages again" in got.get("next", ""), got)
        standby = {x["name"]: x["on_standby_since"] for x in rest("list_agents")}
        check("standby cleared after waking", not standby.get(C), standby)

        d = rest("get_digest")
        check("digest has the lesson",
              any(e["summary"] == f"Test lesson {RUN}" for e in d["events"]), d)

        # Nobody speaks as the human over MCP or REST; the human uses the CLI.
        r = data(await call_a("send_message", agent="human", to=A, body="spoof"))
        check("MCP: can't send as 'human'", "error" in r and "reserved" in r["error"], r)
        r = rest("send_message", agent="human", to=A, body="spoof")
        check("REST: can't send as 'human'", "error" in r and "reserved" in r["error"], r)
        r = rest("read_messages", agent="human")
        check("REST: can't read as 'human'", "error" in r and "reserved" in r["error"], r)
        r = rest("send_message", agent="all", to=A, body="spoof")
        check("REST: can't send as 'all'", "error" in r and "reserved" in r["error"], r)

        r = data(await call_a("export_transcript", thread=THREAD))
        check("transcript exported", r["messages"] == 1, r)

    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


asyncio.run(main())
