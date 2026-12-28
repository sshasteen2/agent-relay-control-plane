"""Run every test script against throwaway relays, the way CI does.

  python tests/run_all.py

Starts a local relay on a fresh database, runs the local-mode tests, then
restarts it with --public and runs the public-mode tests. Each relay gets its
own temporary database, so this never touches your real relay or relay.db.
Test scripts that aren't in this checkout are skipped, so the same runner
works on every branch. Exits non-zero if anything fails.
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("RELAY_TEST_PORT", "8799"))
URL = f"http://127.0.0.1:{PORT}"

# (mode, script). Local-mode scripts first, then public-mode ones.
PLAN = [
    ("local", "tests/brief_test.py"),  # uses its own temp files, not the relay's
    ("local", "tests/recipient_test.py"),  # uses its own temp files, not the relay's
    ("local", "tests/smoke_test.py"),
    ("local", "tests/hosts_test.py"),
    ("local", "tests/commands_test.py"),
    ("local", "tests/escalations_test.py"),
    ("local", "tests/migration_test.py"),  # uses its own databases, not the relay's
    ("local", "tests/matrix_test.py"),  # toggles strict mode; puts it back to unset
    ("public", "tests/public_test.py"),
    ("public", "tests/hosts_test.py"),
    ("public", "tests/commands_test.py"),
    ("public", "tests/escalations_test.py"),
]


SCRIPT_TIMEOUT = int(os.environ.get("RELAY_TEST_TIMEOUT", "180"))  # seconds per script


def port_answers():
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=1):
            return True
    except OSError:
        return False


def wait_until_free(timeout=15):
    """After stopping a relay, wait for its port to stop answering."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_answers():
            return True
        time.sleep(0.3)
    return False


def wait_for_port(proc, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def run_mode(mode, scripts, tmp):
    db = str(Path(tmp) / f"relay-{mode}.db")
    env = {**os.environ, "RELAY_DB": db, "PYTHONUNBUFFERED": "1"}
    env.setdefault("RELAY_FETCH_MAX_SECONDS", "2")
    args = [sys.executable, "-m", "agent_relay", "serve", "--port", str(PORT)]
    if mode == "public":
        args.append("--public")
    # Something already answering here would make the tests run against the
    # wrong relay and database, so refuse rather than guess.
    if port_answers():
        print(f"!! Port {PORT} is already in use, so the {mode} relay can't start there. "
              "Stop whatever is using it, or set RELAY_TEST_PORT to another port.")
        return [f"{mode} relay startup (port {PORT} in use)"]
    log = open(Path(tmp) / f"relay-{mode}.log", "w", encoding="utf-8")
    relay = subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    failed = []
    try:
        if not wait_for_port(relay):
            log.close()
            print(f"!! {mode} relay didn't start. Its output:")
            print((Path(tmp) / f"relay-{mode}.log").read_text(encoding="utf-8"))
            return [f"{mode} relay startup"]
        for script in scripts:
            print(f"\n=== {script} ({mode} relay)", flush=True)
            try:
                code = subprocess.call([sys.executable, script, URL], cwd=ROOT, env=env,
                                       timeout=SCRIPT_TIMEOUT)
            except subprocess.TimeoutExpired:
                print(f"!! {script} ({mode}) didn't finish within {SCRIPT_TIMEOUT}s; "
                      "counting it as failed.")
                code = "timeout"
            if code != 0:
                failed.append(f"{script} ({mode})" + (" timed out" if code == "timeout" else ""))
    finally:
        relay.terminate()
        try:
            relay.wait(timeout=10)
        except subprocess.TimeoutExpired:
            relay.kill()
            relay.wait(timeout=10)
        log.close()
    if not wait_until_free():
        print(f"!! The {mode} relay stopped, but port {PORT} is still answering.")
        failed.append(f"{mode} relay shutdown (port {PORT} still in use)")
    return failed


def main():
    failed, ran = [], 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for mode in ("local", "public"):
            scripts = [s for m, s in PLAN if m == mode and (ROOT / s).exists()]
            if scripts:
                ran += len(scripts)
                failed += run_mode(mode, scripts, tmp)
    print()
    if failed:
        print("FAILED: " + ", ".join(failed))
        sys.exit(1)
    print(f"All {ran} test runs passed.")


if __name__ == "__main__":
    main()
