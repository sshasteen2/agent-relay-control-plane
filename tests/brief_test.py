"""Check reading brief.md and lessons files, including UTF-8 BOM handling.

  python tests/brief_test.py

Needs no relay: it works on its own throwaway files and database (any
RELAY_DB, RELAY_BRIEF or RELAY_LESSONS_PATH in the environment is ignored).
"""
import gc
import os
import shutil
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="relay-brief-"))
BRIEF = TMP / "brief.md"
LESSONS = TMP / "lessons.md"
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
finally:
    core.LESSONS_PATH = None
    gc.collect()  # let SQLite connections close before cleanup on Windows
    shutil.rmtree(TMP, ignore_errors=True)

print("\nALL PASSED" if not failures else f"\n{failures} CHECK(S) FAILED")
sys.exit(1 if failures else 0)
