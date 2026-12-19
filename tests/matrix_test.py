"""The messaging matrix (#8, phase 1) against a running local relay.

  RELAY_DB=<same db as the relay> python tests/matrix_test.py [http://127.0.0.1:8765]

Turns strict mode on and off in the relay's database and creates throwaway
agents and invites, so run it against a test relay (tests/run_all.py does).
It puts the strict-mode setting back to unset at the end.
"""
import asyncio
import json
import os
import sqlite3
import subprocess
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
A, B, C = f"mx-a-{RUN}", f"mx-b-{RUN}", f"mx-c-{RUN}"
H = core.HUMAN


def http(path, body=None):
    req = urllib.request.Request(BASE + path, json.dumps(body or {}).encode(),
                                 {"Content-Type": "application/json"})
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


def send(sender, to, verified=True, thread="general"):
    """core.send_message, returning the refusal text instead of raising."""
    try:
        core.send_message(sender, to, f"test {RUN}", thread, verified=verified)
        return "sent"
    except core.RelayError as e:
        return str(e)


def messages():
    with core._db() as con:
        return con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]


def grants():
    return {(g["sender"], g["recipient"], g["thread"]): g["source"]
            for g in core.list_grants()["grants"] if RUN in g["sender"]}


def audit(action):
    return [e for e in core.list_core_audit(1000) if e["action"] == action
            and (RUN in (e["target"] or "") or RUN in (e["actor"] or ""))]


async def main():
    # Start from "strict mode never chosen", as on a fresh install.
    with core._db() as con:
        con.execute("DELETE FROM core_settings WHERE key IN ('strict_mode', 'strict_first_on_at')")
    check("strict mode starts unset", core.strict_mode() == "unset", core.strict_mode())
    # Reads must not need the write lock: hold it elsewhere and read.
    writer = sqlite3.connect(core.DB_PATH, timeout=1)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        core.list_agents()
        check("a read works while another connection holds the write lock",
              time.monotonic() - started < 5)
    except sqlite3.OperationalError as e:
        check("a read works while another connection holds the write lock", False, repr(e))
    finally:
        writer.rollback()
        writer.close()

    for name in (A, B, C):
        core.register(name, harness="test")
    with core._db() as con:
        con.execute("UPDATE agents SET brief_seen=? WHERE name IN (?,?,?)",
                    (core.brief_version(), A, B, C))
        # An unregistered sender in the history must not be carried over.
        con.execute("INSERT INTO messages (sender, recipients, thread, body, created_at) "
                    "VALUES (?,?,?,?,?)", (f"ghost-{RUN}", A, "general", "x", core.now()))

    # History before strict mode: direct (A->B), a named list (B->A,C), a
    # broadcast (C->all), messages with the human, all while strict is unset.
    check("unset: anyone can message anyone", send(A, B) == "sent" and send(B, f"{A},{C}") == "sent"
          and send(C, "all") == "sent" and send(C, H) == "sent" and send(H, C) == "sent")
    check("unset: unverified senders still work (local mode as today)",
          send(A, C, verified=False) == "sent")

    # The human allows A <-> B before strict mode is ever on: that stays theirs.
    core.allow(A, B, actor=H)

    # serve --public turns strict mode on only when it's unset.
    r = core.enable_strict_if_unset()
    pairs = [p for p in r["carried_over"] if RUN in p[0]]
    check("--public turns strict mode on the first time", r["strict"] == "on" and r["changed"], r)
    check("carry-over: direct and named-list pairs, not broadcasts, the human, "
          "unregistered senders, or pairs the human already allowed",
          pairs == [[A, C], [B, C]], pairs)
    g = grants()
    check("carried-over grants are one-way for observed directions only, marked carried_over",
          g.get((A, C, "")) == "carried_over" and g.get((B, C, "")) == "carried_over"
          and (C, A, "") not in g and (C, B, "") not in g, g)
    check("a grant made before strict mode stays the human's",
          g.get((A, B, "")) == "human" and g.get((B, A, "")) == "human", g)
    check("carry-over is audited once per new direction", len(audit("carried_over")) == 2,
          audit("carried_over"))
    lines = core.carried_lines(r["carried_over"])
    check("carried directions are shown for review with reverse hints, without the human's own grant",
          any(f"{A} -> {C}" in line for line in lines)
          and any(f"{C} never messaged {A}; relay allow {C} {A}" in line for line in lines)
          and "relay deny" in lines[-1]
          and not any(f"{A} -> {B}" in line for line in lines), lines)
    r = core.enable_strict_if_unset()
    check("--public again changes nothing", r == {"strict": "on", "changed": False,
                                                    "carried_over": []}, r)

    # Off, more talk, on again: nothing new is carried over.
    core.deny(A, C, actor=H)
    core.set_strict(False, actor=H)
    check("the human can turn it off", core.strict_mode() == "off")
    r = core.enable_strict_if_unset()
    check("--public never overrides the human's 'off'", core.strict_mode() == "off" and
          not r["changed"], r)
    check("off: unallowed pair can talk", send(A, C) == "sent")
    r = core.set_strict(True, actor=H)
    check("turning it back on carries nothing new over",
          r["changed"] and r["carried_over"] == [] and (A, C, "") not in grants(), (r, grants()))

    # The check, strict mode on.
    n = messages()
    err = send(A, B, verified=False)
    check("strict: unverified sender refused", "strict mode" in err and "invite" in err, err)
    refused = audit("message_refused")
    check("strict: unverified refusal audited with no actor class",
          refused and refused[-1]["detail"] == "unverified sender"
          and refused[-1]["actor_class"] is None, refused[-1:])
    check("strict: allowed pair (carried over) can talk", send(A, B) == "sent")
    err = send(A, C)
    check("strict: pair without a grant refused, with the human's fix",
          f"relay allow {A} {C}" in err, err)
    check("strict: refusal audited", audit("message_refused")[-1]["detail"] == f"relay allow {A} {C}",
          audit("message_refused")[-1:])
    err = send(A, f"{C},{C}")
    check("a recipient named twice gets one hint", err.count(f"relay allow {A} {C}") == 1, err)
    err = send(A, f"{B},{C}")
    check("strict: a list with one unallowed recipient is refused as a whole",
          "nothing was sent" in err and f"relay allow {A} {C}" in err, err)
    check("strict: refused messages are not stored", messages() == n + 1, (messages(), n))

    core.allow(A, C, actor=H)
    check("allow is two-way", send(A, C) == "sent" and send(C, A) == "sent")
    check("an explicit allow is marked human", grants()[(A, C, "")] == "human", grants())
    core.deny(A, C, actor=H)
    core.allow(C, A, one_way=True, actor=H)
    check("--one-way allows one direction only",
          send(C, A) == "sent" and f"relay allow {A} {C}" in send(A, C))
    check("deny removes the grant", core.deny(C, A, one_way=True, actor=H)["removed"] == [f"{C}->{A}"]
          and f"relay allow {C} {A}" in send(C, A))

    check("strict: broadcast needs its own grant", f"relay allow {A} --broadcast" in send(A, "all"))
    check("a broadcast grant doesn't come from pair grants", f"relay allow {B} --broadcast" in
          send(B, f"{A},all"))
    core.allow(A, broadcast=True, actor=H)
    check("allow --broadcast lets it message all", send(A, "all") == "sent")
    core.deny(A, broadcast=True, actor=H)
    check("deny --broadcast takes it back", "--broadcast" in send(A, "all"))

    check("the human is always reachable", send(C, H) == "sent")
    check("the human can message anyone and broadcast", send(H, C) == "sent" and
          send(H, "all") == "sent")
    core.allow(C, B, one_way=True, actor=H)
    with core._db() as con:
        con.execute("INSERT INTO message_grants VALUES (?,?,?,?,?)",
                    (C, B, f"side-{RUN}", core.now(), "human"))
    r_deny = core.deny(C, B, one_way=True, actor=H)
    check("deny defaults to the general thread and leaves thread-scoped grants alone",
          r_deny["removed"] == [f"{C}->{B}"]
          and (C, B, "") not in grants() and (C, B, f"side-{RUN}") in grants(),
          (r_deny, grants()))
    check("a thread-scoped grant (reserved column) allows only that thread",
          send(C, B, thread=f"side-{RUN}") == "sent" and f"relay allow {C} {B}" in send(C, B))
    cli = subprocess.run([sys.executable, "-m", "agent_relay", "deny", C, B, "--one-way",
                          "--thread", f"side-{RUN}"], env=os.environ, capture_output=True, text=True)
    check("CLI: deny --thread removes the scoped grant and prints it",
          cli.returncode == 0 and f"Removed: {C}->{B} (thread side-{RUN})" in cli.stdout
          and (C, B, f"side-{RUN}") not in grants()
          and f"relay allow {C} {B}" in send(C, B, thread=f"side-{RUN}"),
          (cli.returncode, cli.stdout, cli.stderr))
    core.allow(A, C, actor=H)
    cli = subprocess.run([sys.executable, "-m", "agent_relay", "deny", A, C],
                         env=os.environ, capture_output=True, text=True)
    removed_lines = [line for line in cli.stdout.splitlines() if line.startswith("Removed: ")]
    check("CLI: deny reports one line per row removed",
          cli.returncode == 0 and len(removed_lines) == 2, (cli.returncode, cli.stdout))
    try:
        core.deny(A, broadcast=True, thread=f"side-{RUN}", actor=H)
        check("deny --broadcast with --thread refused", False)
    except core.RelayError:
        check("deny --broadcast with --thread refused", True)

    owner = f"mx-owner-{RUN}"
    with core._db() as con:
        con.execute("INSERT INTO identity_classes VALUES (?, 'owner')", (owner,))
    bad_calls = [((A, H), {}), ((A, A), {}), (("all", A), {}), ((A, owner), {}),
                 ((A, B), {"broadcast": True}), ((A,), {"broadcast": True, "one_way": True}),
                 ((A,), {})]
    for args, kw in bad_calls:
        for fn in (core.allow, core.deny):
            try:
                fn(*args, actor=H, **kw)
                check(f"{fn.__name__}{args} {kw} refused", False)
            except core.RelayError:
                check(f"{fn.__name__}{args} {kw} refused", True)
    with core._db() as con:
        con.execute("DELETE FROM identity_classes WHERE identity=?", (owner,))
    check("a refused --broadcast call granted nothing",
          A not in core.list_grants()["broadcast"], core.list_grants()["broadcast"])
    cli = subprocess.run([sys.executable, "-m", "agent_relay", "allow", A, B, "--broadcast"],
                         env=os.environ, capture_output=True, text=True)
    check("CLI: allow <a> <b> --broadcast is refused, not half-done",
          cli.returncode != 0 and "--broadcast" in cli.stderr
          and A not in core.list_grants()["broadcast"], (cli.returncode, cli.stderr))
    cli = subprocess.run([sys.executable, "-m", "agent_relay", "deny", A, "--broadcast",
                          "--one-way"], env=os.environ, capture_output=True, text=True)
    check("CLI: --broadcast with --one-way is refused", cli.returncode != 0, cli.stderr)

    # Over the server: verified comes from the invite, never from the caller.
    ta = core.create_invite(A)
    code, r = http("/api/send_message", {"agent": A, "to": B, "body": "x"})
    check("REST without an invite is refused in strict mode", code == 400 and
          "strict mode" in r["error"], (code, r))
    code, r = http("/api/send_message", {"agent": A, "to": B, "body": "x", "verified": True})
    check("REST can't claim verified: true without an invite", code == 400 and
          "strict mode" in r["error"], (code, r))
    code, r = http(f"/a/{ta}/api/send_message", {"to": B, "body": "x", "verified": False})
    check("REST with an invite is verified whatever the body says", code == 200 and r["sent"],
          (code, r))
    code, r = http(f"/a/{ta}/api/send_message", {"to": C, "body": "x"})
    check("REST with an invite still needs a grant", code == 400 and
          f"relay allow {A} {C}" in r["error"], (code, r))
    async with Client(f"{BASE}/a/{ta}/mcp") as a, Client(f"{BASE}/mcp") as anon:
        r = data(await a.call_tool("send_message", {"to": B, "body": "x"}))
        check("MCP with an invite is verified", r.get("sent"), r)
        r = data(await a.call_tool("send_message", {"to": C, "body": "x"}))
        check("MCP with an invite still needs a grant", f"relay allow {A} {C}" in r.get("error", ""), r)
        r = data(await anon.call_tool("send_message", {"agent": A, "to": B, "body": "x"}))
        check("MCP without an invite is refused in strict mode", "strict mode" in r.get("error", ""), r)

    # Capability gate: allow, deny and set_strict require 'matrix.manage'.
    def expect_refused(label, fn):
        try:
            fn()
            check(label, False, "succeeded unexpectedly")
        except core.RelayError as e:
            check(label, "matrix.manage" in str(e), str(e))

    expect_refused("agent-class actor refused on core.allow (broadcast)",
                   lambda: core.allow(A, broadcast=True, actor=A))
    check("refused agent allow granted no broadcast",
          A not in core.list_grants()["broadcast"], core.list_grants()["broadcast"])
    expect_refused("agent-class actor refused on core.allow (pair)",
                   lambda: core.allow(A, C, actor=A))
    check("refused agent allow created no pair grant", (A, C, "") not in grants(), grants())
    expect_refused("agent-class actor refused on core.deny",
                   lambda: core.deny(A, B, actor=A))
    check("refused agent deny left existing grant intact",
          (A, B, "") in grants() and (B, A, "") in grants(), grants())
    expect_refused("agent-class actor refused on core.set_strict",
                   lambda: core.set_strict(False, actor=A))
    check("refused agent set_strict left strict mode on",
          core.strict_mode() == "on", core.strict_mode())
    expect_refused("missing actor refused on core.allow (no silent human default)",
                   lambda: core.allow(A, C))
    expect_refused("missing actor refused on core.deny",
                   lambda: core.deny(A, B))
    expect_refused("missing actor refused on core.set_strict",
                   lambda: core.set_strict(False))
    refused_mgr = [e for e in core.list_core_audit(1000)
                   if e["result"] == "refused" and e["actor"] == A
                   and "matrix.manage" in (e["detail"] or "")]
    check("agent matrix.manage refusals are audited with actor_class 'agent'",
          {e["action"] for e in refused_mgr} >= {"allow", "deny", "strict_off"}
          and all(e["actor_class"] == "agent" for e in refused_mgr), refused_mgr)

    # Another owner-class identity holds matrix.manage via class_capabilities.
    mgr = f"mx-mgr-{RUN}"
    with core._db() as con:
        con.execute("INSERT INTO identity_classes VALUES (?, 'owner')", (mgr,))
    try:
        check("owner-class identity can call core.allow",
              core.allow(A, C, one_way=True, actor=mgr)["allowed"] == [f"{A}->{C}"])
        check("owner-class identity can call core.deny",
              core.deny(A, C, one_way=True, actor=mgr)["removed"] == [f"{A}->{C}"])
        check("owner-class identity can call core.set_strict",
              core.set_strict(False, actor=mgr)["strict"] == "off"
              and core.set_strict(True, actor=mgr)["strict"] == "on")
    finally:
        with core._db() as con:
            con.execute("DELETE FROM identity_classes WHERE identity=?", (mgr,))

    # Upgrading a DB that only had 'broadcast' seeds 'matrix.manage' without breaking reads.
    with core._db() as con:
        con.execute("DELETE FROM class_capabilities WHERE class='owner' AND capability='matrix.manage'")
    with core._db() as con:
        caps = {r[0] for r in con.execute(
            "SELECT capability FROM class_capabilities WHERE class='owner'")}
    check("missing owner capability is re-seeded on open",
          {"broadcast", "matrix.manage"} <= caps, caps)

    # Nobody unverified sends as the human, strict mode or not — and every
    # impersonation attempt (core, REST, MCP) leaves an audit row.
    core.set_strict(False, actor=H)
    def imp_rows():
        return [e for e in core.list_core_audit(1000)
                if e["action"] == "message_refused" and e["actor"] == H
                and e["detail"] == "impersonating the human" and e["actor_class"] is None]

    before_imp = len(imp_rows())
    check("the core refuses an unverified 'human' sender even with strict mode off",
          "relay CLI" in send(H, A, verified=False))
    check("core impersonation attempt is audited with no actor class",
          len(imp_rows()) == before_imp + 1, imp_rows()[-2:])

    code, r = http("/api/send_message", {"agent": H, "to": A, "body": "x"})
    check("REST self-declared 'human' is refused and audited",
          code == 400 and "reserved" in r.get("error", "")
          and len(imp_rows()) == before_imp + 2, (code, r, len(imp_rows())))
    async with Client(f"{BASE}/mcp") as anon:
        r = data(await anon.call_tool("send_message", {"agent": H, "to": A, "body": "x"}))
        check("MCP self-declared 'human' is refused and audited",
              "reserved" in r.get("error", "") and len(imp_rows()) == before_imp + 3,
              (r, len(imp_rows())))
    tc = core.create_invite(C)
    code, r = http(f"/a/{tc}/api/send_message", {"agent": H, "to": A, "body": "x"})
    named = [e for e in core.list_core_audit(1000) if e["action"] == "message_refused"
             and e["actor"] == C and e["detail"] == "impersonating the human"]
    check("an invited agent naming itself 'human' is refused and audited as itself",
          code == 400 and len(named) == 1, (code, r, named))

    # An older relay (no matrix) still runs on this database, and fails open.
    con = sqlite3.connect(core.DB_PATH)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS agents (name TEXT PRIMARY KEY, role TEXT, harness TEXT,
                brief_seen TEXT, joined_at TEXT, last_seen TEXT);
            CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender TEXT, recipients TEXT, thread TEXT, body TEXT, created_at TEXT);""")
        con.execute("INSERT INTO messages (sender, recipients, thread, body, created_at) "
                    "VALUES (?,?,?,?,?)", (A, C, "general", "old relay", core.now()))
        con.commit()
        check("an older relay runs on the matrix tables (and doesn't enforce them)", True)
    except sqlite3.Error as e:
        check("an older relay runs on the matrix tables", False, repr(e))
    finally:
        con.close()

    actions = {e["action"] for e in core.list_core_audit(1000)}
    check("the core audit has grants, denials, strict changes and refusals",
          {"allow", "deny", "strict_on", "strict_off", "carried_over",
           "message_refused"} <= actions, actions)

    core.revoke_invite(A)
    with core._db() as con:
        con.execute("DELETE FROM core_settings WHERE key IN ('strict_mode', 'strict_first_on_at')")
    print("\nALL PASSED" if not check.failed else "\nSOME CHECKS FAILED")
    sys.exit(1 if check.failed else 0)


asyncio.run(main())
