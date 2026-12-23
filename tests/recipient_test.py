"""Check exact, case-sensitive recipient matching in _FOR_ME.

  python tests/recipient_test.py

Needs no relay: it works on its own throwaway files and database (any
RELAY_DB, RELAY_BRIEF or RELAY_LESSONS_PATH in the environment is ignored).
"""
import gc
import os
import shutil
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="relay-recipient-"))
BRIEF = TMP / "brief.md"
BRIEF.write_text("# Brief\n", encoding="utf-8")
os.environ["RELAY_DB"] = str(TMP / "relay.db")
os.environ["RELAY_BRIEF"] = str(BRIEF)
os.environ.pop("RELAY_LESSONS_PATH", None)

sys.path.insert(0, ".")
from agent_relay import core  # noqa: E402

failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        failures += 1


try:
    for name in ("sender", "bot-1", "bot_1", "claude", "Claude"):
        core.register(name, role="tester", harness="test")
        core.get_brief(name)

    # 1. Underscore in a name must not act as a LIKE single-character wildcard.
    core.send_message("sender", "bot-1", "only for bot-1", thread="t1")
    check("bot_1 unread_count ignores message to bot-1",
          core.unread_count("bot_1") == 0, core.unread_count("bot_1"))
    got = core.read_messages("bot_1")["messages"]
    check("bot_1 read_messages ignores message to bot-1",
          got == [], [m["body"] for m in got])
    check("bot-1 unread_count sees its own message",
          core.unread_count("bot-1") == 1, core.unread_count("bot-1"))
    got = core.read_messages("bot-1")["messages"]
    check("bot-1 read_messages receives its own message",
          [m["body"] for m in got] == ["only for bot-1"], got)

    # 2. Recipient matching must be case-sensitive.
    core.send_message("sender", "claude", "only for lowercase claude", thread="t2")
    check("Claude unread_count ignores message to claude",
          core.unread_count("Claude") == 0, core.unread_count("Claude"))
    got = core.read_messages("Claude")["messages"]
    check("Claude read_messages ignores message to claude",
          got == [], [m["body"] for m in got])
    check("claude unread_count sees its own message",
          core.unread_count("claude") == 1, core.unread_count("claude"))
    got = core.read_messages("claude")["messages"]
    check("claude read_messages receives its own message",
          [m["body"] for m in got] == ["only for lowercase claude"], got)

    # 3. Positive control: comma-separated recipient list matches exact names only.
    core.send_message("sender", "bot-1,claude", "for two exact agents", thread="t3")
    check("bot_1 ignores comma list containing bot-1",
          core.unread_count("bot_1") == 0 and core.read_messages("bot_1")["messages"] == [],
          core.unread_count("bot_1"))
    check("Claude ignores comma list containing claude",
          core.unread_count("Claude") == 0 and core.read_messages("Claude")["messages"] == [],
          core.unread_count("Claude"))
    check("bot-1 receives comma-list message",
          core.unread_count("bot-1") == 1
          and [m["body"] for m in core.read_messages("bot-1")["messages"]] == ["for two exact agents"])
    check("claude receives comma-list message",
          core.unread_count("claude") == 1
          and [m["body"] for m in core.read_messages("claude")["messages"]] == ["for two exact agents"])

    # 4. Positive control: broadcast ('all') reaches everyone except sender.
    core.send_message("sender", "all", "broadcast hello", thread="t4")
    check("sender does not see its own broadcast",
          core.unread_count("sender") == 0 and core.read_messages("sender")["messages"] == [],
          core.unread_count("sender"))
    for name in ("bot-1", "bot_1", "claude", "Claude"):
        check(f"{name} receives broadcast",
              core.unread_count(name) == 1
              and [m["body"] for m in core.read_messages(name)["messages"]] == ["broadcast hello"])
finally:
    gc.collect()  # let SQLite connections close before cleanup on Windows
    shutil.rmtree(TMP, ignore_errors=True)

print("\nALL PASSED" if not failures else f"\n{failures} CHECK(S) FAILED")
sys.exit(1 if failures else 0)
