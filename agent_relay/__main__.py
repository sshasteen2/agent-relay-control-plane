"""Command line for running the relay and for you, the human.

  python -m agent_relay serve [--public] [--host H] [--port P]   start the HTTP relay
  python -m agent_relay stdio                         stdio MCP (launched by a harness)
  python -m agent_relay invite <agent> [--url URL] [--host]   create/replace a secret URL
                                                      (--host: for a machine's host agent)
  python -m agent_relay revoke <agent>                cut off an agent's invite
  python -m agent_relay invites                       who has an invite
  python -m agent_relay threads                       list conversation threads
  python -m agent_relay say <to> <message> [--thread T]   message agents as 'human'
  python -m agent_relay nudge [to] [message]          wake agents on standby (default: all)
  python -m agent_relay who                           who's registered and who's on standby
  python -m agent_relay tail [--thread T] [-n N]      show recent messages
  python -m agent_relay digest [--since ISO] [--out FILE]  markdown digest
  python -m agent_relay proposals [--close ID]        brief change proposals
  python -m agent_relay claims [--release RESOURCE]   see or force-release claims
  python -m agent_relay hosts                         machines, whether they're up, their agents
  python -m agent_relay audit [-n N]                  recent control-plane and matrix actions
  python -m agent_relay strict [on|off]               show or set strict mode (the messaging matrix)
  python -m agent_relay allow <a> <b> [--one-way]     let a and b message each other (or only a -> b)
  python -m agent_relay allow <a> --broadcast         let a message 'all'
  python -m agent_relay deny <a> <b> [--one-way] [--thread T]  remove grants (default: general; also: --broadcast)
  python -m agent_relay grants                        the matrix: grants and who may broadcast
  python -m agent_relay forget-host <host>            remove a host and revoke its host invite
"""
import argparse
import os
import sys

from . import core, hosts


def _print_invite(agent: str, token: str, url: str) -> None:
    local = "http://127.0.0.1:8765"
    public = url.rstrip("/") if url else "https://<your-tunnel-address>"
    print(f"""Invite for '{agent}'. Treat these like a password; this is the only time
the secret is shown. Run 'relay invite {agent}' again to replace it.

  From the internet (through your tunnel):
    MCP:   {public}/a/{token}/mcp
    REST:  {public}/a/{token}/api

  From this PC (Claude Code, local workers):
    MCP:   {local}/a/{token}/mcp
    REST:  {local}/a/{token}/api

  Or any address above without /a/..., plus the header:
    Authorization: Bearer {token}

The relay knows it's '{agent}' from this secret, so the agent can leave out
the 'agent' argument.""")
    if not url:
        print("\nTip: pass --url https://... (or set RELAY_PUBLIC_URL) to print the "
              "real tunnel address.")


def _ago(ts: str) -> str:
    from datetime import datetime, timezone
    secs = int((datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds())
    if secs < 90:
        return f"{secs}s ago"
    if secs < 5400:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


def main() -> None:
    p = argparse.ArgumentParser(prog="agent_relay")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--public", action="store_true",
                   help="invite-only mode, for exposing through a tunnel")
    sub.add_parser("stdio")
    s = sub.add_parser("invite")
    s.add_argument("agent")
    s.add_argument("--url", default=os.environ.get("RELAY_PUBLIC_URL", ""))
    s.add_argument("--host", action="store_true",
                   help="this invite is for a machine's host agent")
    s = sub.add_parser("revoke")
    s.add_argument("agent")
    sub.add_parser("invites")
    sub.add_parser("threads")
    s = sub.add_parser("say")
    s.add_argument("to")
    s.add_argument("message")
    s.add_argument("--thread", default="general")
    s = sub.add_parser("nudge")
    s.add_argument("to", nargs="?", default="all")
    s.add_argument("message", nargs="?",
                   default="Nudge from human: check the relay and carry on with the brief.")
    s.add_argument("--thread", default="general")
    sub.add_parser("who")
    s = sub.add_parser("tail")
    s.add_argument("--thread", default="general")
    s.add_argument("-n", type=int, default=20)
    s = sub.add_parser("digest")
    s.add_argument("--since", default="")
    s.add_argument("--out")
    s = sub.add_parser("proposals")
    s.add_argument("--close", type=int)
    s = sub.add_parser("claims")
    s.add_argument("--release")
    sub.add_parser("hosts")
    s = sub.add_parser("audit")
    s.add_argument("-n", type=int, default=30)
    s = sub.add_parser("forget-host")
    s.add_argument("host")
    s = sub.add_parser("strict")
    s.add_argument("state", nargs="?", choices=core.STRICT_STATES)
    for verb in ("allow", "deny"):
        s = sub.add_parser(verb)
        s.add_argument("a")
        s.add_argument("b", nargs="?", default="")
        s.add_argument("--one-way", action="store_true", help="only a -> b")
        s.add_argument("--broadcast", action="store_true", help="a -> all")
        if verb == "deny":
            s.add_argument("--thread", default="",
                           help="remove only grants scoped to this thread (default: general)")
    sub.add_parser("grants")
    a = p.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if a.cmd in ("serve", "stdio"):
        from . import server
        server.serve_http(a.host, a.port, a.public) if a.cmd == "serve" \
            else server.serve_stdio()
    elif a.cmd == "invite":
        token = core.create_invite(a.agent)
        if a.host:
            hosts.mark_host_invite(a.agent)
        else:
            hosts.unmark_host_invite(a.agent)
        _print_invite(a.agent, token, a.url)
        if a.host:
            print(f"\nThis is a host invite: '{a.agent}' can register as a machine "
                  "(host_register / host_heartbeat).")
    elif a.cmd == "revoke":
        hosts.unmark_host_invite(a.agent)
        print(f"Revoked {a.agent}'s invite." if core.revoke_invite(a.agent)
              else f"{a.agent} had no invite.")
    elif a.cmd == "invites":
        for i in core.list_invites() or [{"agent": "(none yet)", "created_at": ""}]:
            print(f"{i['agent']:<14} {i['created_at']}")
    elif a.cmd == "threads":
        for t in core.list_threads():
            print(f"{t['thread']:<20} {t['messages']:>4} msgs  last {t['last_message']}  "
                  f"({t['participants']})")
    elif a.cmd == "say":
        print(core.send_message(core.HUMAN, a.to, a.message, a.thread, verified=True))
    elif a.cmd == "nudge":
        sent = core.send_message(core.HUMAN, a.to, a.message, a.thread, verified=True)
        targets = None if a.to == "all" else set(sent["to"])
        awake, asleep = [], []
        for ag in core.list_agents():
            if targets is None or ag["name"] in targets:
                (awake if ag["on_standby_since"] else asleep).append(ag["name"])
        print(f"Nudge sent to {a.to}.")
        if awake:
            print("Wakes now (on standby): " + ", ".join(awake))
        if asleep:
            print("Not on standby; will see it next time they check: " + ", ".join(asleep))
    elif a.cmd == "who":
        for ag in core.list_agents():
            state = (f"on standby since {ag['on_standby_since']}" if ag["on_standby_since"]
                     else f"not on standby (last seen {ag['last_seen']})")
            print(f"{ag['name']:<14} {state}")
    elif a.cmd == "tail":
        for m in core.read_thread(a.thread, a.n):
            print(f"[{m['created_at']}] {m['sender']} -> {m['recipients']}: {m['body']}\n")
    elif a.cmd == "digest":
        md = core.get_digest(a.since, fmt="markdown")
        if a.out:
            open(a.out, "w", encoding="utf-8").write(md)
            print(f"Wrote {a.out}")
        else:
            print(md)
    elif a.cmd == "proposals":
        with core._db() as con:
            if a.close:
                con.execute("UPDATE proposals SET status='closed' WHERE id=?", (a.close,))
            for r in con.execute("SELECT * FROM proposals WHERE status='pending'"):
                print(f"#{r['id']} {r['agent']} ({r['created_at']}): {r['proposal']}")
    elif a.cmd == "claims":
        if a.release:
            print(core.release(core.HUMAN, a.release, force=True))
        for c in core.list_claims():
            print(f"{c['resource']}: {c['agent']} since {c['claimed_at']} {c['note']}")
    elif a.cmd == "hosts":
        hosts.check_dropoffs()
        rows = hosts.list_hosts()
        if not rows:
            print("No hosts yet. A host agent joins with its own invite "
                  "(relay invite <host-name> --host).")
        for h in rows:
            mark = "UP  " if h["status"] == "up" else "DOWN"
            print(f"{mark} {h['name']:<16} last heard {_ago(h['last_seen'])}  "
                  f"{h['platform'] or ''} {h['agent_version'] or ''}  "
                  f"tier ceiling {h['tier_ceiling']}".rstrip())
            if h["labels"]:
                print("       labels " + "  ".join(f"{k}={v}" for k, v in h["labels"].items()))
            for ag in h["agents"]:
                detail = f"  ({ag['detail']})" if ag["detail"] else ""
                since = f" for {_ago(ag['since'])[:-4]}" if ag["since"] else ""
                print(f"       {ag['agent']:<18} {ag['state'] + since:<20} "
                      f"{ag['harness'] or ''}{detail}")
        direct = [r for r in hosts.list_status() if r["source"] == "direct"]
        if direct:
            print("Direct (connected to the relay themselves):")
            for r in direct:
                print(f"       {r['agent']:<18} {r['state']:<20} {r['harness'] or ''}  "
                      f"last active {_ago(r['last_seen'])}")
    elif a.cmd == "audit":
        rows = [(e["at"], f"(tier {e['tier']})", e) for e in hosts.list_audit(a.n)]
        rows += [(e["at"], "(matrix)", e) for e in core.list_core_audit(a.n)]
        for at, kind, e in sorted(rows, key=lambda r: r[0])[-a.n:]:
            print(f"[{at}] {e['actor']} {e['action']} {kind} "
                  f"{e['target'] or ''} {e['result']} {e['detail'] or ''}".rstrip())
    elif a.cmd == "strict":
        if a.state:
            r = core.set_strict(a.state == "on", actor=core.HUMAN)
            print(f"Strict mode is {r['strict']}." + ("" if r["changed"] else " (unchanged)"))
            for line in core.carried_lines(r["carried_over"]):
                print(line)
        else:
            state = core.strict_mode()
            print(f"Strict mode: {state}" + (" (serve --public will turn it on)"
                                             if state == "unset" else ""))
    elif a.cmd in ("allow", "deny"):
        try:
            if a.cmd == "allow":
                r = core.allow(a.a, a.b, one_way=a.one_way, broadcast=a.broadcast,
                               actor=core.HUMAN)
            else:
                r = core.deny(a.a, a.b, one_way=a.one_way, broadcast=a.broadcast,
                              thread=a.thread, actor=core.HUMAN)
        except core.RelayError as e:
            sys.exit(str(e))
        if a.cmd == "allow":
            print("Allowed: " + ", ".join(r["allowed"]))
        elif r["removed"]:
            for item in r["removed"]:
                print(f"Removed: {item}")
        else:
            print("Nothing to remove.")
        if core.strict_mode() != "on":
            print("Note: strict mode isn't on, so grants aren't enforced yet (relay strict on).")
    elif a.cmd == "grants":
        g = core.list_grants()
        print(f"Strict mode: {g['strict']}. The human is always reachable both ways.")
        for r in g["grants"]:
            scope = f" (thread {r['thread']})" if r["thread"] else ""
            print(f"  {r['sender']} -> {r['recipient']}{scope}  [{r['source']}]")
        if not g["grants"]:
            print("  No grants yet.")
        print("May broadcast: " + (", ".join(g["broadcast"]) or "only the human"))
    elif a.cmd == "forget-host":
        print(f"Forgot {a.host} and revoked its host invite. To bring it back: "
              f"relay invite {a.host} --host" if hosts.forget_host(a.host)
              else f"No host named {a.host}.")


if __name__ == "__main__":
    main()
