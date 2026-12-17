"""Check the hub's schema migrations, including rollback to the previous hub.

  python tests/migration_test.py

Needs no relay: it works on its own throwaway databases (any RELAY_DB in the
environment is ignored). "Rollback" here means the previous hub version running
on a migrated database, so the v0 hub's exact SQL is frozen below and replayed
against it. If a migration breaks that, this test fails.
"""
import gc
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="relay-migration-"))
os.environ["RELAY_DB"] = str(TMP / "upgraded.db")  # before importing agent_relay

sys.path.insert(0, ".")
from agent_relay import core, hosts  # noqa: E402

failures = 0


def check(label, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + label + (f"  -> {detail}" if not cond else ""))
    if not cond:
        failures += 1


# ---- The v0 hub (main at 9c2179b), frozen: its schema and every write it makes.
V0_SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    name TEXT PRIMARY KEY, platform TEXT, agent_version TEXT,
    registered_at TEXT, last_seen TEXT, status TEXT DEFAULT 'up');
CREATE TABLE IF NOT EXISTS host_agents (
    host TEXT, agent TEXT, harness TEXT, state TEXT, detail TEXT,
    updated_at TEXT, PRIMARY KEY (host, agent));
CREATE TABLE IF NOT EXISTS host_invites (
    name TEXT PRIMARY KEY, created_at TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, actor TEXT, action TEXT,
    tier TEXT, target TEXT, result TEXT, detail TEXT);
"""


def v0_hub_writes(con, host, agents, ts="2026-12-15T00:00:00+00:00", state="working"):
    """What the v0 hub does on mark_host_invite, host_register, host_heartbeat,
    an audit entry, the watchdog and forget_host, statement for statement."""
    con.execute("INSERT OR REPLACE INTO host_invites VALUES (?,?)", (host, ts))
    con.execute(
        """INSERT INTO hosts (name, platform, agent_version, registered_at, last_seen, status)
           VALUES (?,?,?,?,?, 'up')
           ON CONFLICT(name) DO UPDATE SET platform=excluded.platform,
           agent_version=excluded.agent_version, last_seen=excluded.last_seen,
           status='up'""",
        (host, "linux", "0.1.0", ts, ts))
    con.execute("INSERT INTO audit_log (at, actor, action, tier, target, result, detail) "
                "VALUES (?,?,?,?,?,?,?)", (ts, host, "host_register", "view", host, "ok", ""))
    con.execute("UPDATE hosts SET last_seen=?, status='up' WHERE name=?", (ts, host))
    con.execute("DELETE FROM host_agents WHERE host=?", (host,))
    con.executemany("INSERT INTO host_agents VALUES (?,?,?,?,?,?)",
                    [(host, a, "custom", state, "", ts) for a in agents])
    con.execute("UPDATE hosts SET status='down' WHERE name=?", (host,))
    con.execute("UPDATE hosts SET status='up' WHERE name=?", (host,))


def v0_hub_reads(con, host):
    hosts_rows = con.execute("SELECT * FROM hosts ORDER BY name").fetchall()
    agents = con.execute("SELECT agent, harness, state, detail, updated_at FROM host_agents "
                         "WHERE host=? ORDER BY agent", (host,)).fetchall()
    audit = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 50").fetchall()
    return hosts_rows, agents, audit


def v0_forget(con, host):
    con.execute("DELETE FROM hosts WHERE name=?", (host,))
    con.execute("DELETE FROM host_agents WHERE host=?", (host,))
    con.execute("DELETE FROM host_invites WHERE name=?", (host,))


def columns(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def raw(path):
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    return con


# ---- 1. A database written by the v0 hub.
core._db().close()  # the relay core's own tables
con = raw(os.environ["RELAY_DB"])
con.executescript(V0_SCHEMA)
v0_hub_writes(con, "old-host", ["a1", "a2"])
con.commit()
check("v0 database starts with no hub schema version",
      "schema_versions" not in {r[0] for r in con.execute(
          "SELECT name FROM sqlite_master WHERE type='table'")})
con.close()

# ---- 2. Upgrade it, twice.
with hosts._con() as con:
    v = hosts._version(con)
    check("upgrade reaches the current schema version", v == hosts.SCHEMA_VERSION, v)
    again = hosts.migrate(con)
    check("running the migration again changes nothing", again == hosts.SCHEMA_VERSION, again)
    check("hosts gained drivers, actions, tier_ceiling",
          {"drivers", "actions", "tier_ceiling"} <= columns(con, "hosts"), columns(con, "hosts"))
    check("audit_log gained actor_class", "actor_class" in columns(con, "audit_log"))
    check("hosts gained labels", "labels" in columns(con, "hosts"), columns(con, "hosts"))
    check("host_agents is left alone (an older hub inserts into it positionally)",
          columns(con, "host_agents") == {"host", "agent", "harness", "state", "detail",
                                          "updated_at"}, columns(con, "host_agents"))
    check("host_agent_meta exists",
          {"host", "agent", "since", "accepts_mid_turn_input"} <= columns(con, "host_agent_meta"))
    row = con.execute("SELECT * FROM hosts WHERE name='old-host'").fetchone()
    check("existing host row kept, new columns empty",
          row and row["platform"] == "linux" and row["tier_ceiling"] is None, dict(row or {}))
    n = con.execute("SELECT COUNT(*) FROM host_agents WHERE host='old-host'").fetchone()[0]
    check("existing agent rows kept", n == 2, n)

# ---- 3. The current hub works on the upgraded database.
host = "new-host"
hosts.mark_host_invite(host)
reply = hosts.host_register(host, platform="windows", agent_version="0.1.0")
check("current hub: register works after upgrade", reply.get("registered") == host, reply)
hb = hosts.host_heartbeat(host, [{"agent": "b1", "state": "standby"}])
check("current hub: heartbeat works after upgrade", hb.get("ok") is True, hb)
listed = {h["name"]: h for h in hosts.list_hosts()}
check("current hub: list_hosts shows both hosts", {"old-host", host} <= set(listed), set(listed))
with hosts._con() as con:
    made = con.execute("SELECT COUNT(*) FROM host_agent_meta WHERE host=?", (host,)).fetchone()[0]
check("current hub: heartbeat writes the agent's meta row", made == 1, made)
check("current hub: forget_host works", hosts.forget_host(host))
with hosts._con() as con:
    left = con.execute("SELECT COUNT(*) FROM host_agent_meta WHERE host=?", (host,)).fetchone()[0]
check("forget_host also clears the host's meta rows", left == 0, left)

# Labels set before the rollback, by a current host agent.
hosts.host_register("old-host", v=1, name="old-host", os="linux", host_agent="0.2.0",
                    labels={"node": "old.example.lan"})

# A hub from before labels (schema 1) on this database: it sees a newer
# schema version and leaves the tables alone.
saved = hosts.SCHEMA_VERSION
hosts.SCHEMA_VERSION = 1
try:
    with hosts._con() as con:
        check("a hub from before labels runs on the labels schema without migrating",
              hosts.migrate(con) == saved, hosts._version(con))
finally:
    hosts.SCHEMA_VERSION = saved

# An agent the current hub reports working, with meta, before the rollback.
# Its since is backdated so a reused row would be easy to spot.
STALE_SINCE = "2026-01-01T00:00:00+00:00"
hosts.host_heartbeat("old-host", [{"agent": "a1", "state": "working",
                                   "accepts_mid_turn_input": True}], v=1)
with hosts._con() as con:
    con.execute("UPDATE host_agent_meta SET since=? WHERE host='old-host'", (STALE_SINCE,))

# ---- 4. Roll back: the v0 hub runs on the upgraded database.
con = raw(os.environ["RELAY_DB"])
try:
    v0_hub_writes(con, "old-host", ["a1", "a3"], ts="2026-12-16T00:00:00+00:00",
                  state="idle")  # a1 survives the rollback, but its state changes
    v0_hub_writes(con, "rollback-host", ["c1"])
    con.commit()
    hosts_rows, agents, audit = v0_hub_reads(con, "old-host")
    check("rollback: v0 register, heartbeat and audit writes all succeed", True)
    check("rollback: v0 reads see its own writes",
          [a["agent"] for a in agents] == ["a1", "a3"] and len(hosts_rows) == 2,
          ([a["agent"] for a in agents], len(hosts_rows)))
    v0_forget(con, "rollback-host")
    con.commit()
    check("rollback: v0 forget_host succeeds", True)
except sqlite3.Error as e:
    check("rollback: v0 hub runs on the upgraded database", False, repr(e))
finally:
    con.close()

# ---- 5. Re-upgrade after the rollback.
with hosts._con() as con:
    check("re-upgrade after rollback is a no-op", hosts._version(con) == hosts.SCHEMA_VERSION)
    n = con.execute("SELECT COUNT(*) FROM host_agents WHERE host='old-host'").fetchone()[0]
    check("re-upgrade keeps rows the v0 hub wrote meanwhile", n == 2, n)
    # A meta row whose agent the v0 hub has since dropped (it never touches meta).
    con.execute("INSERT OR REPLACE INTO host_agent_meta VALUES "
                "('old-host', 'ghost', '2026-12-15T00:00:00+00:00', 1, "
                "'2026-12-15T00:00:00+00:00')")
old = next(h for h in hosts.list_hosts() if h["name"] == "old-host")
check("after rollback + re-upgrade, meta from before the rollback is ignored, "
      "even for an agent the v0 hub kept",
      [(a["agent"], a["state"], a["since"], a["accepts_mid_turn_input"])
       for a in old["agents"]] == [("a1", "idle", None, None), ("a3", "idle", None, None)],
      old["agents"])
hosts.host_heartbeat("old-host", [{"agent": "a1", "state": "idle"}], v=1)
old = next(h for h in hosts.list_hosts() if h["name"] == "old-host")
check("the next heartbeat starts a fresh since instead of reusing the old one",
      old["agents"][0]["since"] not in (None, STALE_SINCE), old["agents"])
with hosts._con() as con:
    meta = [r[0] for r in con.execute(
        "SELECT agent FROM host_agent_meta WHERE host='old-host'")]
check("the next heartbeat replaces leftover meta rows", meta == ["a1"], meta)
check("labels survive a rollback whose hub re-registered the host",
      old["labels"] == {"node": "old.example.lan"}, old.get("labels"))

# ---- 5b. The database file is replaced while this process keeps running.
del con
gc.collect()  # the hub's connections close when collected; Windows won't delete an open file
for suffix in ("", "-wal", "-shm"):
    Path(os.environ["RELAY_DB"] + suffix).unlink(missing_ok=True)
with hosts._con() as con:
    check("a replaced database file is migrated again",
          hosts._version(con) == hosts.SCHEMA_VERSION
          and "since" in columns(con, "host_agent_meta"))
check("forget_host works on the replaced database", hosts.forget_host("nobody") is False)

# ---- 6. A brand-new database, migrated by several processes' worth of connections at once.
fresh = TMP / "fresh.db"
errors = []


def migrate_fresh():
    try:
        c = raw(str(fresh))
        c.executescript(hosts.SCHEMA)
        hosts.migrate(c)
        c.close()
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))


threads = [threading.Thread(target=migrate_fresh) for _ in range(6)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("concurrent migrations of a fresh database don't collide", not errors, errors)
c = raw(str(fresh))
check("fresh database ends at the current version", hosts._version(c) == hosts.SCHEMA_VERSION)
c.close()

print("\nALL PASSED" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
