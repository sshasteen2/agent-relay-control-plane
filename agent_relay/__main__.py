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
  python -m agent_relay host-ceiling <host> <1-3>     set a host's command tier ceiling
  python -m agent_relay command <host> <action> ...   queue a command for a host
  python -m agent_relay commands [id] [--host H] [--open]  list or inspect commands
  python -m agent_relay cancel <cmd_id>               cancel a queued command
  python -m agent_relay escalations [--host H] [--all]  list open escalation cards
  python -m agent_relay answer <id> [option] [--host H] [--text T]  answer an escalation
"""
import argparse
import json
import os
import re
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


def _parse_duration(spec: str) -> int:
    """Parse a positive duration like '30', '30s', '10m', or '1h' into seconds."""
    match = re.fullmatch(r"(\d+)([smh]?)", spec.strip().lower())
    if not match:
        raise core.RelayError(
            f"Invalid duration {spec!r}; use seconds or a suffix s/m/h (e.g. 60s, 10m, 1h).")
    value, unit = int(match.group(1)), match.group(2)
    mult = {"": 1, "s": 1, "m": 60, "h": 3600}[unit]
    secs = value * mult
    if secs <= 0:
        raise core.RelayError("Duration must be greater than zero.")
    return secs


def _print_closed(closed: dict) -> None:
    """Print commands an invite change or forget closed. The hub audited them
    and sent no alert; a delivered command says the action may have run."""
    rejected = closed.get("rejected") or []
    failed = closed.get("failed") or []
    if rejected:
        print(f"Closed {len(rejected)} queued command(s):")
        for c in rejected:
            print(f"  {c['id']}  {c['action']}  {c['agent'] or '-'}")
    if failed:
        print(f"Closed {len(failed)} delivered command(s) without a result "
              "(the action may have run):")
        for c in failed:
            print(f"  {c['id']}  {c['action']}  {c['agent'] or '-'}  {c['detail']}")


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
    s = sub.add_parser("host-ceiling")
    s.add_argument("host")
    s.add_argument("ceiling", type=int, help="tier ceiling (1-3)")
    s = sub.add_parser("command")
    s.add_argument("host")
    s.add_argument("action")
    s.add_argument("--agent")
    s.add_argument("--text")
    s.add_argument("--timeout", type=float, dest="timeout_s",
                   help="optional timeout_s for agent.prompt")
    s.add_argument("--harness")
    s.add_argument("--mode", choices=hosts.START_MODES)
    s.add_argument("--cwd")
    s.add_argument("--arg", action="append", dest="start_args",
                   help="repeatable arg for agent.start")
    s.add_argument("--expires", help="shorter expiry, e.g. 60s, 10m, 1h")
    s = sub.add_parser("commands")
    s.add_argument("cmd_id", nargs="?", help="optional command id to inspect")
    s.add_argument("--host")
    s.add_argument("--open", action="store_true", dest="open_only",
                   help="only queued or delivered commands")
    s.add_argument("-n", type=int, default=30)
    s = sub.add_parser("cancel")
    s.add_argument("cmd_id")
    s = sub.add_parser("escalations")
    s.add_argument("--host")
    s.add_argument("--all", action="store_true", dest="show_all",
                   help="include closed escalations and cards past the alert TTL")
    s.add_argument("-n", type=int, default=30)
    s = sub.add_parser("answer")
    s.add_argument("escalation_id")
    s.add_argument("option_pos", nargs="?", help="chosen option id")
    s.add_argument("--host", help="host name (needed if escalation_id exists on multiple hosts)")
    s.add_argument("--option", dest="option_flag", help="chosen option id")
    s.add_argument("--text", help="free-text answer (or prompt text for generic 'prompt')")
    s.add_argument("--confirm-standing-permission", action="store_true",
                   help="confirm an option with standing-permission risk")
    s.add_argument("--expires", help="shorter expiry for the queued command, e.g. 60s, 10m")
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
            closed = hosts.mark_host_invite(a.agent)
        else:
            closed = hosts.unmark_host_invite(a.agent, reason="invite_replaced")
        _print_invite(a.agent, token, a.url)
        if a.host:
            print(f"\nThis is a host invite: '{a.agent}' can register as a machine "
                  "(host_register / host_heartbeat).")
        _print_closed(closed)
    elif a.cmd == "revoke":
        closed = hosts.unmark_host_invite(a.agent)
        print(f"Revoked {a.agent}'s invite." if core.revoke_invite(a.agent)
              else f"{a.agent} had no invite.")
        _print_closed(closed)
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
            queued = f"  queued {h['queued_commands']}" if h.get("queued_commands") else ""
            print((f"{mark} {h['name']:<16} last heard {_ago(h['last_seen'])}  "
                   f"{h['platform'] or ''} {h['agent_version'] or ''}  "
                   f"tier ceiling {h['tier_ceiling']}{queued}").rstrip())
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
        forgotten = hosts.forget_host(a.host)
        if forgotten["forgotten"]:
            print(f"Forgot {a.host} and revoked its host invite. To bring it back: "
                  f"relay invite {a.host} --host")
            _print_closed(forgotten)
        else:
            print(f"No host named {a.host}.")
    elif a.cmd == "host-ceiling":
        try:
            res = hosts.set_tier_ceiling(a.host, a.ceiling, actor=core.HUMAN)
        except core.RelayError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Set {res['host']} tier ceiling to {res['tier_ceiling']} "
              f"({hosts.TIERS[res['tier_ceiling']]}).")
        if res["rejected_commands"]:
            print(f"Closed {len(res['rejected_commands'])} queued command(s) above "
                  "the new ceiling:")
            for cid in res["rejected_commands"]:
                c = hosts.get_command(cid) or {"action": "?", "agent": None}
                print(f"  {cid}  {c['action']}  {c['agent'] or '-'}")
    elif a.cmd == "command":
        cmd_args = {}
        if a.agent is not None:
            cmd_args["agent"] = a.agent
        if a.text is not None:
            cmd_args["text"] = a.text
        if a.timeout_s is not None:
            cmd_args["timeout_s"] = a.timeout_s
        if a.harness is not None:
            cmd_args["harness"] = a.harness
        if a.mode is not None:
            cmd_args["mode"] = a.mode
        if a.cwd is not None:
            cmd_args["cwd"] = a.cwd
        if a.start_args is not None:
            cmd_args["args"] = a.start_args
        try:
            expires_in = _parse_duration(a.expires) if a.expires is not None else None
            cmd = hosts.queue_command(a.host, a.action, cmd_args, expires_in=expires_in,
                                      issued_by=core.HUMAN)
        except core.RelayError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Queued {cmd['id']} ({cmd['action']} on {cmd['host']}, tier {cmd['tier']}, "
              f"expires {cmd['expires_at']}).")
        host_info = next((h for h in hosts.list_hosts() if h["name"] == a.host), None)
        if host_info and host_info.get("last_fetch_at") is None:
            print(f"Warning: host '{a.host}' has never called host_fetch; this command "
                  "will wait until a fetch-capable host agent connects or it expires.",
                  file=sys.stderr)
    elif a.cmd == "commands":
        hosts.expire_commands()
        if a.cmd_id:
            cmd = hosts.get_command(a.cmd_id)
            if cmd is None:
                print(f"Error: Unknown command '{a.cmd_id}'.", file=sys.stderr)
                sys.exit(1)
            print(json.dumps(cmd, indent=2))
        else:
            rows = hosts.list_commands(host=a.host, open_only=a.open_only, limit=a.n)
            if not rows:
                print("No commands.")
            for c in rows:
                target = f"{c['host']}/{c['agent']}" if c["agent"] else c["host"]
                status = c["state"] if c["state"] != "closed" else f"closed({c['outcome']})"
                extra = f"  reason={c['reason']}" if c["reason"] else ""
                print(f"{c['id']}  {status:<20} tier={c['tier']}  {c['action']:<16} "
                      f"{target:<20} expires={c['expires_at']}{extra}")
    elif a.cmd == "cancel":
        try:
            cmd = hosts.cancel_command(a.cmd_id, actor=core.HUMAN)
        except core.RelayError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Cancelled {cmd['id']} ({cmd['action']} on {cmd['host']}).")
    elif a.cmd == "escalations":
        rows = hosts.list_escalations(
            host=a.host, include_closed=a.show_all,
            include_expired_ttl=a.show_all, limit=a.n)
        if not rows:
            print("No open escalations." if not a.show_all else "No escalations.")
        for e in rows:
            if not e["open"]:
                reason = e["close_reason"] or "invite_changed"
                status = f"closed({reason})"
            elif e["in_flight_command_id"]:
                status = f"in-flight({e['in_flight_command_id']})"
            else:
                status = "open"
            print(f"{e['escalation_id']}  {status:<28} {e['kind']:<8} "
                  f"{e['host']}/{e['agent']}  {_ago(e['created_at'])}")
            if e["text"]:
                print(f"  {e['text']}")
            opts = e["offered_options"]
            if opts:
                parts = []
                for o in opts:
                    mark = " [standing-permission]" if o.get("risk") != "normal" else ""
                    parts.append(f"{o['id']} ({o['label']}{mark})")
                print("  options: " + ", ".join(parts))
            if e["kind"] == "blocked" and e["withheld_by_ceiling"]:
                print(f"  note: options withheld by tier ceiling; raise with: "
                      f"relay host-ceiling {e['host']} 2")
    elif a.cmd == "answer":
        if a.option_pos is not None and a.option_flag is not None:
            print("Error: pass the option either positionally or with --option, not both.",
                  file=sys.stderr)
            sys.exit(1)
        chosen_option = a.option_flag if a.option_flag is not None else a.option_pos
        try:
            expires_in = _parse_duration(a.expires) if a.expires is not None else None
            res = hosts.answer_escalation(
                a.escalation_id, host=a.host, option=chosen_option, text=a.text,
                confirm_standing_permission=a.confirm_standing_permission,
                issued_by=core.HUMAN, expires_in=expires_in)
        except core.RelayError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        for c in res.get("expired_commands") or []:
            print(f"Closed {c['id']}  {c['action']}  {c['agent'] or '-'}  "
                  "(expired before delivery)")
        if res["closed"]:
            print(f"Ignored escalation {res['escalation_id']} "
                  f"({res['host']}/{res['agent']}); card closed.")
        else:
            cmd = res["command"]
            print(f"Queued {cmd['id']} ({cmd['action']} for {res['host']}/{res['agent']}, "
                  f"tier {cmd['tier']}, expires {cmd['expires_at']}).")


if __name__ == "__main__":
    main()
