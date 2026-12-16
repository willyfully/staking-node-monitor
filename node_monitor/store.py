"""SQLite storage for samples, incidents, epoch results and validator states."""

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS client_samples (
    ts INTEGER NOT NULL,
    client TEXT NOT NULL,
    kind TEXT NOT NULL,            -- 'cc' or 'ec'
    ok INTEGER NOT NULL,
    reachable INTEGER NOT NULL,
    lag REAL,                      -- cc: head lag in slots; ec: head block age in seconds
    peers INTEGER,
    version TEXT,
    problems TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples ON client_samples(client, kind, ts);

CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    opened INTEGER NOT NULL,
    closed INTEGER,
    last_notified INTEGER,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_incidents ON incidents(key, opened);

CREATE TABLE IF NOT EXISTS epochs (
    epoch INTEGER NOT NULL,
    grp TEXT NOT NULL,
    ts INTEGER NOT NULL,
    active INTEGER,
    live INTEGER,
    missed TEXT,                   -- JSON list of indices not seen live
    actual_gwei INTEGER,           -- head+target+source rewards (attestation rewards API)
    ideal_gwei INTEGER,
    PRIMARY KEY (epoch, grp)
);

CREATE TABLE IF NOT EXISTS proposals (
    slot INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    grp TEXT NOT NULL,
    validator_index INTEGER NOT NULL,
    status TEXT NOT NULL           -- 'proposed' or 'missed'
);

CREATE TABLE IF NOT EXISTS validators (
    pubkey TEXT PRIMARY KEY,
    grp TEXT NOT NULL,
    idx INTEGER,
    status TEXT,
    effective_balance INTEGER,
    updated INTEGER
);

CREATE TABLE IF NOT EXISTS validator_events (
    ts INTEGER NOT NULL,
    grp TEXT NOT NULL,
    pubkey TEXT NOT NULL,
    idx INTEGER,
    old_status TEXT,
    new_status TEXT
);

CREATE TABLE IF NOT EXISTS host_samples (
    ts INTEGER NOT NULL,
    host TEXT NOT NULL,
    reachable INTEGER NOT NULL,
    cpu_pct REAL, iowait_pct REAL, load1 REAL, ncpu INTEGER,
    mem_pct REAL, swap_pct REAL, disk_util_pct REAL, clock_offset REAL
);
CREATE INDEX IF NOT EXISTS idx_host_samples ON host_samples(host, ts);

CREATE TABLE IF NOT EXISTS host_disks (
    ts INTEGER NOT NULL,
    host TEXT NOT NULL,
    mount TEXT NOT NULL,
    size INTEGER, avail INTEGER, used_pct REAL
);
CREATE INDEX IF NOT EXISTS idx_host_disks ON host_disks(host, mount, ts);

CREATE TABLE IF NOT EXISTS client_hourly (
    hour INTEGER NOT NULL, client TEXT NOT NULL, kind TEXT NOT NULL,
    n INTEGER, ok_n INTEGER, lag_avg REAL, lag_p95 REAL, lag_max REAL,
    peers_avg REAL, peers_min INTEGER, version TEXT,
    PRIMARY KEY (hour, client, kind)
);

CREATE TABLE IF NOT EXISTS host_hourly (
    hour INTEGER NOT NULL, host TEXT NOT NULL,
    n INTEGER, reachable_n INTEGER,
    cpu_avg REAL, cpu_p95 REAL, iowait_avg REAL, iowait_p95 REAL, util_avg REAL, util_p95 REAL,
    mem_avg REAL, mem_max REAL, swap_max REAL, load_max REAL,
    cpu_temp_avg REAL, cpu_temp_max REAL, disk_temp_avg REAL, disk_temp_max REAL, offset_max REAL,
    PRIMARY KEY (hour, host)
);

CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    host TEXT,                     -- machine, client or validator group concerned (optional)
    category TEXT NOT NULL,        -- note, version, inventory, config, reboot, validator, disk
    text TEXT NOT NULL,
    source TEXT NOT NULL           -- auto or manual
);
CREATE INDEX IF NOT EXISTS idx_journal ON journal(ts);

CREATE TABLE IF NOT EXISTS disk_health (
    ts INTEGER NOT NULL, host TEXT NOT NULL, disk TEXT NOT NULL, model TEXT,
    wear_pct REAL, spare_pct REAL, media_errors INTEGER, power_on_hours INTEGER,
    written_tb REAL, healthy INTEGER, critical_warning INTEGER
);
CREATE INDEX IF NOT EXISTS idx_disk_health ON disk_health(host, disk, ts);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    def __init__(self, path):
        folder = os.path.dirname(path)
        try:
            if folder:
                os.makedirs(folder, exist_ok=True)
            self.db = sqlite3.connect(path)
        except (OSError, sqlite3.OperationalError) as e:
            raise SystemExit(f"Cannot open the database {path}: {e}\n"
                             f"Create the folder and give it to this user:\n"
                             f"  sudo mkdir -p {folder or '.'} && sudo chown $USER: {folder or '.'}") from e
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        added = [("proposals", "cl_gwei INTEGER"), ("proposals", "el_gwei INTEGER"),
                 ("proposals", "el_source TEXT"), ("host_samples", "cpu_temp REAL"),
                 ("host_samples", "disk_temp REAL"),
                 ("epochs", "missed_chain TEXT")]
        for table, col in added:
            try:  # columns added in a later version
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        self.db.commit()

    def q(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()

    def x(self, sql, args=()):
        cur = self.db.execute(sql, args)
        self.db.commit()
        return cur

    # --- key/value ---
    def get(self, key, default=None):
        rows = self.q("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set(self, key, value):
        self.x("INSERT INTO kv(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    # --- samples ---
    def add_sample(self, ts, client, kind, s):
        self.x("INSERT INTO client_samples VALUES (?,?,?,?,?,?,?,?,?)",
               (ts, client, kind, int(s["ok"]), int(s["reachable"]), s.get("lag"),
                s.get("peers"), s.get("version"), "; ".join(s["problems"])))

    def add_host_sample(self, ts, host, s, save_disks):
        self.x("INSERT INTO host_samples(ts, host, reachable, cpu_pct, iowait_pct, load1, ncpu, mem_pct, "
               "swap_pct, disk_util_pct, clock_offset, cpu_temp, disk_temp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (ts, host, int(s["reachable"]), s.get("cpu_pct"), s.get("iowait_pct"), s.get("load1"),
                s.get("ncpu"), s.get("mem_pct"), s.get("swap_pct"), s.get("disk_util_pct"),
                s.get("clock_offset"), s.get("cpu_temp"), s.get("disk_temp")))
        if save_disks:
            for d in s.get("disks", []):
                self.x("INSERT INTO host_disks VALUES (?,?,?,?,?,?)",
                       (ts, host, d["mount"], int(d["size"]), int(d["avail"]), d["used_pct"]))

    # --- incidents ---
    def open_incidents(self):
        return self.q("SELECT * FROM incidents WHERE closed IS NULL")

    def open_incident(self, key, severity, title, details, ts):
        cur = self.x("INSERT INTO incidents(key, severity, title, opened, last_notified, details) "
                     "VALUES (?,?,?,?,?,?)", (key, severity, title, ts, ts, details))
        return cur.lastrowid

    def update_incident(self, incident_id, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE incidents SET {cols} WHERE id=?", (*fields.values(), incident_id))

    # --- validators ---
    def validators(self, grp=None):
        if grp:
            return self.q("SELECT * FROM validators WHERE grp=?", (grp,))
        return self.q("SELECT * FROM validators")

    def upsert_validator(self, pubkey, grp, idx, status, eff, ts):
        self.x("INSERT INTO validators VALUES (?,?,?,?,?,?) ON CONFLICT(pubkey) DO UPDATE SET "
               "grp=excluded.grp, idx=excluded.idx, status=excluded.status, "
               "effective_balance=excluded.effective_balance, updated=excluded.updated",
               (pubkey, grp, idx, status, eff, ts))

    def add_validator_event(self, ts, grp, pubkey, idx, old, new):
        self.x("INSERT INTO validator_events VALUES (?,?,?,?,?,?)", (ts, grp, pubkey, idx, old, new))

    # --- epochs ---
    def save_liveness(self, epoch, grp, ts, active, live, missed):
        self.x("INSERT INTO epochs(epoch, grp, ts, active, live, missed) VALUES (?,?,?,?,?,?) "
               "ON CONFLICT(epoch, grp) DO UPDATE SET active=excluded.active, live=excluded.live, "
               "missed=excluded.missed", (epoch, grp, ts, active, live, json.dumps(missed)))

    def save_rewards(self, epoch, grp, ts, actual, ideal, missed_chain, active=None):
        self.x("INSERT INTO epochs(epoch, grp, ts, active, actual_gwei, ideal_gwei, missed_chain) "
               "VALUES (?,?,?,?,?,?,?) "
               "ON CONFLICT(epoch, grp) DO UPDATE SET actual_gwei=excluded.actual_gwei, "
               "ideal_gwei=excluded.ideal_gwei, missed_chain=excluded.missed_chain, "
               "active=COALESCE(epochs.active, excluded.active)",
               (epoch, grp, ts, active, actual, ideal, json.dumps(missed_chain)))

    def epoch_misses(self, grp, first_epoch, last_epoch):
        """[(epoch, active, [missed indices])] using on-chain results when known, else liveness."""
        rows = self.q("SELECT epoch, active, missed, missed_chain FROM epochs WHERE grp=? AND epoch>=? "
                      "AND epoch<=? ORDER BY epoch", (grp, first_epoch, last_epoch))
        out = []
        for r in rows:
            raw = r["missed_chain"] if r["missed_chain"] is not None else r["missed"]
            if raw is None:
                continue
            out.append((r["epoch"], r["active"], json.loads(raw)))
        return out

    def save_proposal(self, slot, ts, grp, idx, status, cl_gwei=None, el_gwei=None, el_source=None):
        self.x("INSERT OR REPLACE INTO proposals(slot, ts, grp, validator_index, status, cl_gwei, el_gwei, "
               "el_source) VALUES (?,?,?,?,?,?,?,?)", (slot, ts, grp, idx, status, cl_gwei, el_gwei, el_source))

    # --- journal ---
    def add_journal(self, ts, category, text, host=None, source="auto"):
        self.x("INSERT INTO journal(ts, host, category, text, source) VALUES (?,?,?,?,?)",
               (ts, host, category, text, source))

    def journal(self, since, until=None):
        return self.q("SELECT * FROM journal WHERE ts>=? AND ts<=? ORDER BY ts, id",
                      (since, until if until is not None else 2**40))

    # --- disk health ---
    def add_disk_health(self, ts, host, disk, h):
        self.x("INSERT INTO disk_health VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (ts, host, disk, h.get("model"), h.get("wear_pct"), h.get("spare_pct"), h.get("media_errors"),
                h.get("power_on_hours"), h.get("written_tb"),
                None if h.get("healthy") is None else int(h["healthy"]), h.get("critical_warning")))

    # --- backups ---
    def backup(self, folder, keep, now=None):
        """Consistent copy of the database (safe while the monitor runs) into
        folder/monitor-YYYY-MM-DD.db; keeps the `keep` most recent copies. Returns the path."""
        from datetime import datetime, timezone
        os.makedirs(folder, exist_ok=True)
        day = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%d")
        path = os.path.join(folder, f"monitor-{day}.db")
        tmp = path + ".tmp"
        dest = sqlite3.connect(tmp)
        try:
            self.db.backup(dest)
        finally:
            dest.close()
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        copies = sorted(f for f in os.listdir(folder) if f.startswith("monitor-") and f.endswith(".db"))
        for old in copies[:-keep] if keep > 0 else []:
            os.remove(os.path.join(folder, old))
        return path

    # --- maintenance ---
    def prune(self, retention_days):
        """Delete raw per-minute samples older than retention_days (0 = keep everything).
        Hourly aggregates, epochs, proposals, incidents, events, disks and the journal are kept."""
        if retention_days <= 0:
            return
        cutoff = int(time.time()) - retention_days * 86400
        rolled = self.get("rollup_hour", 0)
        for table in ("client_samples", "host_samples"):
            # never drop samples that have not been aggregated yet
            self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (min(cutoff, rolled),))
        self.db.commit()
