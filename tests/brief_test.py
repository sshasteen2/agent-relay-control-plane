"""Check reading brief.md and lessons files, including UTF-8 BOM handling
and a clear error when a file is not UTF-8.

  python tests/brief_test.py

Needs no running relay: it works on its own throwaway files and database (any
RELAY_DB, RELAY_BRIEF or RELAY_LESSONS_PATH in the environment is ignored).
The REST and MCP checks call the handlers in-process.
"""
import asyncio
import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from starlette.requests import Request

TMP = Path(tempfile.mkdtemp(prefix="relay-brief-"))
BRIEF = TMP / "brief.md"
LESSONS = TMP / "lessons.md"
os.environ["RELAY_DB"] = str(TMP / "relay.db")
os.environ["RELAY_BRIEF"] = str(BRIEF)
os.environ.pop("RELAY_LESSONS_PATH", None)

sys.path.insert(0, ".")
from agent_relay import core, server  # noqa: E402

failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        failures += 1


def hides_layout(msg):
    """The error names the file, not where it lives. Remote agents see it."""
    banned = [str(TMP), str(BRIEF), str(LESSONS), str(core.BRIEF_PATH),
              BRIEF.name, LESSONS.name]
    if core.LESSONS_PATH:
        banned.append(str(core.LESSONS_PATH))
        banned.append(Path(core.LESSONS_PATH).name)
    return not any(part and part in msg for part in banned)


def utf8_error(msg, which):
    return which in msg and "save it as UTF-8" in msg and hides_layout(msg)


def raises_utf8(label, fn, which):
    """RelayError naming which file, with no path, never a decode crash."""
    try:
        got = fn()
    except core.RelayError as e:
        msg = str(e)
        check(label, utf8_error(msg, which), msg)
        return msg
    except UnicodeDecodeError as e:
        check(label, False, f"UnicodeDecodeError leaked: {e}")
        return ""
    check(label, False, f"no error, got {got!r}")
    return ""


def reports_utf8(label, result, which):
    msg = result.get("error", "") if isinstance(result, dict) else ""
    check(label, utf8_error(msg, which) and "Traceback" not in msg, result)


def rest_call(tool, body):
    payload = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": f"/api/{tool}",
        "raw_path": f"/api/{tool}".encode(), "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8765),
        "path_params": {"tool": tool},
    }
    return asyncio.run(server.api_call(Request(scope, receive)))


SAMPLE_BRIEF = "# Project Brief\n\nShip the relay cleanly.\n"
SAMPLE_LESSONS = "- Always strip BOMs on Windows.\n"

try:
    # Plain UTF-8 brief (no BOM) baseline.
    BRIEF.write_bytes(SAMPLE_BRIEF.encode("utf-8"))
    plain_text = core.brief_text()
    plain_version = core.brief_version()
    check("plain UTF-8 brief reads unchanged", plain_text == SAMPLE_BRIEF, repr(plain_text))

    core.register("bom-tester", role="tester", harness="test")
    plain_got = core.get_brief("bom-tester")
    check("get_brief matches plain brief_text and version",
          plain_got["brief"] == SAMPLE_BRIEF and plain_got["version"] == plain_version,
          plain_got)

    # Same brief written with a leading UTF-8 BOM (as PowerShell 5.1 / Notepad do).
    BRIEF.write_bytes(b"\xef\xbb\xbf" + SAMPLE_BRIEF.encode("utf-8"))
    bom_text = core.brief_text()
    bom_version = core.brief_version()
    check("BOM brief strips leading U+FEFF in brief_text()",
          not bom_text.startswith("\ufeff") and bom_text == SAMPLE_BRIEF,
          repr(bom_text))
    check("BOM brief has the same brief_version() as plain UTF-8",
          bom_version == plain_version,
          (bom_version, plain_version))

    bom_got = core.get_brief("bom-tester")
    check("get_brief strips U+FEFF and keeps the same version",
          not bom_got["brief"].startswith("\ufeff")
          and bom_got["brief"] == SAMPLE_BRIEF
          and bom_got["version"] == plain_version,
          bom_got)

    # Lessons file also goes through _read(); verify BOM stripping there too.
    core.LESSONS_PATH = str(LESSONS)
    LESSONS.write_bytes(SAMPLE_LESSONS.encode("utf-8"))
    plain_with_lessons = core.brief_text()
    plain_with_lessons_ver = core.brief_version()

    LESSONS.write_bytes(b"\xef\xbb\xbf" + SAMPLE_LESSONS.encode("utf-8"))
    bom_with_lessons = core.brief_text()
    bom_with_lessons_ver = core.brief_version()
    check("BOM lessons file has no U+FEFF in brief_text()",
          "\ufeff" not in bom_with_lessons and bom_with_lessons == plain_with_lessons,
          repr(bom_with_lessons))
    check("BOM lessons file keeps the same brief_version()",
          bom_with_lessons_ver == plain_with_lessons_ver,
          (bom_with_lessons_ver, plain_with_lessons_ver))

    # Encoding errors. REST (api_call) and MCP (_call / the tool functions)
    # already turn a RelayError into a client error. The human's CLI never
    # reads these files; `who` is the check that a bad brief doesn't crash it.
    core.LESSONS_PATH = None
    with core._db() as con:
        seen_before = con.execute("SELECT brief_seen FROM agents WHERE name=?",
                                  ("bom-tester",)).fetchone()[0]

    BRIEF.write_bytes("Not UTF-8".encode("utf-16"))  # BOM + UTF-16, as Out-File does
    raises_utf8("UTF-16 brief_text() names the brief, not its path", core.brief_text, "The brief")
    raises_utf8("UTF-16 brief_version() names the brief, not its path", core.brief_version, "The brief")
    raises_utf8("UTF-16 get_brief() names the brief, not its path",
                lambda: core.get_brief("bom-tester"), "The brief")
    raises_utf8("UTF-16 send_message() names the brief, not its path",
                lambda: core.send_message("bom-tester", "human", "hi"), "The brief")
    raises_utf8("UTF-16 claim() names the brief, not its path",
                lambda: core.claim("bom-tester", "notes.md"), "The brief")
    raises_utf8("UTF-16 log_event() names the brief, not its path",
                lambda: core.log_event("bom-tester", "note", "hi"), "The brief")
    raises_utf8("UTF-16 read_messages() names the brief, not its path",
                lambda: core.read_messages("bom-tester"), "The brief")
    with core._db() as con:
        seen_after = con.execute("SELECT brief_seen FROM agents WHERE name=?",
                                 ("bom-tester",)).fetchone()[0]
    check("a failed read does not record a new brief_seen",
          seen_after == seen_before, (seen_before, seen_after))

    reports_utf8("MCP get_brief names the brief, not its path",
                 server.get_brief(None, "bom-tester"), "The brief")
    reports_utf8("MCP send_message names the brief, not its path",
                 server.send_message(None, "human", "hi", agent="bom-tester"), "The brief")
    reports_utf8("MCP read_messages names the brief, not its path",
                 server.read_messages(None, agent="bom-tester"), "The brief")
    core.send_message(core.HUMAN, "bom-tester", "ping", verified=True)
    reports_utf8("MCP wait_for_messages names the brief, not its path",
                 asyncio.run(server.wait_for_messages(None, 5, "bom-tester")), "The brief")

    resp = rest_call("get_brief", {"agent": "bom-tester"})
    body = json.loads(resp.body)
    check("REST get_brief is 400, not 500, and hides the path",
          resp.status_code == 400 and utf8_error(body.get("error", ""), "The brief"),
          (resp.status_code, body))
    resp = rest_call("send_message", {"agent": "bom-tester", "to": "human", "body": "hi"})
    body = json.loads(resp.body)
    check("REST send_message is 400, not 500, and hides the path",
          resp.status_code == 400 and utf8_error(body.get("error", ""), "The brief"),
          (resp.status_code, body))

    cli = subprocess.run([sys.executable, "-m", "agent_relay", "who"],
                         env=os.environ.copy(), capture_output=True, text=True)
    check("CLI who does not read brief.md, so a UTF-16 brief is not a traceback",
          cli.returncode == 0 and "Traceback" not in cli.stderr and "Traceback" not in cli.stdout
          and "bom-tester" in cli.stdout,
          (cli.returncode, cli.stdout, cli.stderr))

    BRIEF.write_bytes("caf\xe9".encode("latin-1"))
    raises_utf8("a non-UTF-16 bad encoding also names the brief, not its path",
                core.brief_text, "The brief")

    # Valid files keep working after a bad read, including a UTF-8 BOM and
    # the empty-brief placeholder.
    BRIEF.write_bytes(b"")
    check("empty brief still uses the placeholder",
          core.brief_text().startswith("(No brief yet"), repr(core.brief_text()))
    BRIEF.write_bytes(b"\xef\xbb\xbf")
    check("BOM-only brief still uses the placeholder",
          core.brief_text().startswith("(No brief yet"), repr(core.brief_text()))
    BRIEF.write_bytes(b"\xef\xbb\xbf" + SAMPLE_BRIEF.encode("utf-8"))
    check("UTF-8 BOM brief still reads after an encoding error",
          core.brief_text() == SAMPLE_BRIEF, repr(core.brief_text()))
    got = server.get_brief(None, "bom-tester")
    check("MCP get_brief returns the brief once it is UTF-8 again",
          got.get("brief") == SAMPLE_BRIEF and "error" not in got, got)
    resp = rest_call("get_brief", {"agent": "bom-tester"})
    body = json.loads(resp.body)
    check("REST get_brief returns the brief once it is UTF-8 again",
          resp.status_code == 200 and body.get("brief") == SAMPLE_BRIEF,
          (resp.status_code, body))

    core.LESSONS_PATH = str(LESSONS)
    LESSONS.write_bytes("A lesson".encode("utf-16"))
    lessons_which = "The lessons file (RELAY_LESSONS_PATH)"
    msg = raises_utf8("UTF-16 lessons file names the lessons file, not its path",
                      core.brief_text, lessons_which)
    check("a bad lessons file is named, not the brief or a path",
          msg and msg.startswith(lessons_which) and "The brief" not in msg and hides_layout(msg),
          msg)
    reports_utf8("MCP get_brief names a bad lessons file, not its path",
                 server.get_brief(None, "bom-tester"), lessons_which)
    resp = rest_call("get_brief", {"agent": "bom-tester"})
    body = json.loads(resp.body)
    check("REST get_brief names a bad lessons file, not its path",
          resp.status_code == 400 and utf8_error(body.get("error", ""), lessons_which),
          (resp.status_code, body))
    core.LESSONS_PATH = str(TMP / "missing-lessons.md")
    check("a missing lessons file is still ignored",
          core.brief_text() == SAMPLE_BRIEF, repr(core.brief_text()))
    LESSONS.write_bytes(b"\xef\xbb\xbf" + SAMPLE_LESSONS.encode("utf-8"))
    core.LESSONS_PATH = str(LESSONS)
    restored = core.brief_text()
    check("UTF-8 BOM lessons still append after an encoding error",
          restored.startswith(SAMPLE_BRIEF) and "\ufeff" not in restored
          and SAMPLE_LESSONS.strip() in restored, repr(restored))
finally:
    core.LESSONS_PATH = None
    gc.collect()  # let SQLite connections close before cleanup on Windows
    shutil.rmtree(TMP, ignore_errors=True)

print("\nALL PASSED" if not failures else f"\n{failures} CHECK(S) FAILED")
sys.exit(1 if failures else 0)
