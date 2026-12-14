"""Build docs/example-report.{txt,html}: a daily report rendered by the real report code from
30 days of synthetic but realistic data (generic names, made-up figures).

    python3 scripts/make_example_report.py
"""

import json
import math
import os
import random
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from node_monitor.config import ClientPair, Config, Host, ValidatorGroup  # noqa: E402
from node_monitor.report import build_report  # noqa: E402
from node_monitor.store import Store  # noqa: E402

rnd = random.Random(42)
NOW = int(datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc).timestamp())
DAYS = 30
START = NOW - DAYS * 86400
STEP = 60             # one synthetic sample per minute, like the default check_interval
EPOCH = 384
GWEI = 10**9

cfg = Config(check_interval=60, explorer_url="https://beaconcha.in")
cfg.clients = [ClientPair("node-a", "primary", "http://10.0.0.10:5052", "http://10.0.0.10:8545"),
               ClientPair("node-b", "fallback", "http://10.0.0.11:5052", "http://10.0.0.11:8545")]
cfg.hosts = [Host("node-a", ""), Host("validators", ""), Host("node-b", "")]
cfg.groups = [ValidatorGroup("rocketpool-1"), ValidatorGroup("rocketpool-2"), ValidatorGroup("hyperdrive")]

store = Store(":memory:")
db = store.db

# ---------------------------------------------------------------- incidents (start, minutes, key, sev, title)
incidents = [
    (NOW - 26 * 86400 + 3 * 3600, 42, "client:node-b:ec", "warning",
     "node-b (fallback) execution client: syncing (312 blocks behind)"),
    (NOW - 19 * 86400 + 14 * 3600, 6, "client:node-a:cc", "warning",
     "node-a (primary) consensus client: head is 7 slots behind (max 3)"),
    (NOW - 11 * 86400 + 2 * 3600, 18, "client:node-a:ec", "warning",
     "node-a (primary) execution client: RPC unreachable or invalid: ConnectionError"),
    (NOW - 11 * 86400 + 2 * 3600 + 60, 16, "client:node-a:cc", "warning",
     "node-a (primary) consensus client: execution client offline (as seen by the CC)"),
    (NOW - 4 * 86400 + 9 * 3600, 7, "host:node-b:iowait", "warning", "host node-b: CPU iowait 41%"),
    (NOW - 9 * 3600, 4, "client:node-b:cc", "warning",
     "node-b (fallback) consensus client: head is 5 slots behind (max 3)"),
    (NOW - 14 * 3600, 25, "host:node-a:disk_temp:nvme0", "warning", "host node-a: disk nvme0 temperature 72°C"),
    (NOW - 6 * 3600, 13, "validators:rocketpool-2:attestations", "warning",
     "rocketpool-2: 1/18 validator(s) offline (epoch 495870)"),
]
down = {}  # key -> list of (start, end) for sample generation
for start, minutes, key, sev, title in incidents:
    end = start + minutes * 60
    db.execute("INSERT INTO incidents(key, severity, title, opened, closed, last_notified, details) "
               "VALUES (?,?,?,?,?,?,?)", (key, sev, title, start, end, start, ""))
    down.setdefault(key, []).append((start, end))
db.execute("INSERT INTO incidents(key, severity, title, opened, closed, last_notified, details) VALUES "
           "(?,?,?,?,?,?,?)", ("proposal:rocketpool-1", "info", "rocketpool-1: block proposed", NOW - 30000,
                               NOW - 30000, NOW - 30000, ""))
db.execute("DELETE FROM incidents WHERE key LIKE 'proposal:%'")


def is_down(key, ts):
    return any(a <= ts < b for a, b in down.get(key, []))


def diurnal(ts, amplitude):
    hour = (ts % 86400) / 3600
    return amplitude * math.sin((hour - 9) / 24 * 2 * math.pi)


# ---------------------------------------------------------------- client samples
versions = {("node-a", "ec"): "Nethermind/v1.31.4", ("node-a", "cc"): "Nimbus/v25.3.1",
            ("node-b", "ec"): "Geth/v1.15.7-stable", ("node-b", "cc"): "Lighthouse/v7.0.1"}
rows = []
for ts in range(START, NOW, STEP):
    for client in ("node-a", "node-b"):
        for kind in ("ec", "cc"):
            failing = is_down(f"client:{client}:{kind}", ts)
            if kind == "cc":
                lag = rnd.choices([0, 1, 2], [92, 7, 1])[0] if not failing else rnd.randint(4, 9)
                peers = int(rnd.gauss(85 if client == "node-a" else 110, 8))
            else:
                lag = rnd.uniform(1, 14) if not failing else None
                peers = int(rnd.gauss(48, 4))
            if failing and "unreachable" in str(down.get(f"client:{client}:{kind}")):
                peers = None
            rows.append((ts, client, kind, 0 if failing else 1, 1, lag, max(0, peers) if peers else peers,
                         versions[(client, kind)], "problem" if failing else ""))
db.executemany("INSERT INTO client_samples VALUES (?,?,?,?,?,?,?,?,?)", rows)

# ---------------------------------------------------------------- host samples and disks
profiles = {  # cpu, iowait, disk busy, mem, swap, cpu temp, disk temp, ncpu
    "node-a": (22, 2.5, 18, 58, 1, 62, 49, 16),
    "validators": (4, 0.6, 3, 31, 0, 44, 38, 4),
    "node-b": (14, 3.5, 30, 81, 9, 67, 55, 8),
}
rows, disk_rows = [], []
disks = {"node-a": (4000e9, 1650e9, 3.1e9), "validators": (250e9, 205e9, 0.02e9), "node-b": (2000e9, 610e9, 2.4e9)}
for ts in range(START, NOW, STEP):
    recent = ts > NOW - 86400
    for host, (cpu, io, busy, mem, swap, ct, dt, ncpu) in profiles.items():
        spike = rnd.random() < 0.03
        iow = max(0.0, rnd.gauss(io, io / 2) + (rnd.uniform(8, 25) if spike else 0))
        if is_down(f"host:{host}:iowait", ts):
            iow = rnd.uniform(35, 45)
        cpu_v = max(0.5, rnd.gauss(cpu, cpu / 5) + diurnal(ts, cpu / 6))
        busy_v = min(100.0, max(0.0, rnd.gauss(busy, busy / 3) + (rnd.uniform(20, 50) if spike else 0)))
        mem_v = min(99.0, rnd.gauss(mem + (4 if host == "node-b" and recent else 0), 1.5))
        ct_v = rnd.gauss(ct, 3) + diurnal(ts, 3) + cpu_v / 10
        dt_v = rnd.gauss(dt, 2) + diurnal(ts, 2)
        if is_down(f"host:{host}:disk_temp:nvme0", ts):
            dt_v = rnd.uniform(71, 73)
        rows.append((ts, host, 1, cpu_v, iow, cpu_v / 100 * ncpu * 1.4, ncpu, mem_v,
                     max(0.0, rnd.gauss(swap, 0.5)), busy_v, rnd.gauss(0, 0.0015), ct_v, dt_v))
        if ts % 3600 == 0:
            size, avail0, growth = disks[host]
            avail = avail0 + growth * (NOW - ts) / 86400
            disk_rows.append((ts, host, "/", int(size), int(avail), 100.0 * (size - avail) / size))
            if host == "node-a":  # a second, slowly growing data disk
                avail = 5100e9 + 0.8e9 * (NOW - ts) / 86400
                disk_rows.append((ts, host, "/data", int(8000e9), int(avail), 100.0 * (8000e9 - avail) / 8000e9))
db.executemany("INSERT INTO host_samples(ts, host, reachable, cpu_pct, iowait_pct, load1, ncpu, mem_pct, "
               "swap_pct, disk_util_pct, clock_offset, cpu_temp, disk_temp) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
               rows)
db.executemany("INSERT INTO host_disks VALUES (?,?,?,?,?,?)", disk_rows)

# ---------------------------------------------------------------- validators
groups = {"rocketpool-1": (24, 4, 100000), "rocketpool-2": (18, 6, 200000), "hyperdrive": (6, 2, 300000)}
for grp, (active, exited, base) in groups.items():
    for i in range(active + exited):
        status = "active_ongoing" if i < active else "withdrawal_done"
        db.execute("INSERT INTO validators VALUES (?,?,?,?,?,?)",
                   (f"0x{grp}{i:04d}", grp, base + i, status, 32 * GWEI if i < active else 0, NOW))
db.execute("INSERT INTO validator_events VALUES (?,?,?,?,?,?)",
           (NOW - 5 * 3600, "rocketpool-2", "0xrocketpool-20017", 200017, "active_exiting", "exited_unslashed"))
db.execute("INSERT INTO incidents(key, severity, title, opened, closed, last_notified, details) VALUES "
           "(?,?,?,?,?,?,?)", ("validator:rocketpool-2", "info",
                               "rocketpool-2: validator 200017 status active_exiting → exited_unslashed",
                               NOW - 5 * 3600, NOW - 5 * 3600, NOW - 5 * 3600, ""))

IDEAL = 9150  # gwei per validator per epoch for head + target + source
rows = []
first_epoch = START // EPOCH
for epoch in range(first_epoch, NOW // EPOCH):
    ts = epoch * EPOCH
    for grp, (active, _, base) in groups.items():
        p_miss = 0.006 if grp != "rocketpool-2" else 0.009
        if ts > NOW - 86400 and grp == "rocketpool-2":
            p_miss = 0.012
        missed = [base + i for i in range(active) if rnd.random() < p_miss]
        if is_down("client:node-a:cc", ts) and grp != "hyperdrive":
            missed = [base + i for i in range(active) if rnd.random() < 0.5]
        actual = sum(int(IDEAL * rnd.uniform(0.93, 1.0)) for _ in range(active - len(missed)))
        actual -= len(missed) * 6900
        rows.append((epoch, grp, ts, active, active - len(missed), json.dumps(missed), actual,
                     IDEAL * active, json.dumps(missed)))
db.executemany("INSERT INTO epochs(epoch, grp, ts, active, live, missed, actual_gwei, ideal_gwei, missed_chain) "
               "VALUES (?,?,?,?,?,?,?,?,?)", rows)

# about one proposal every 2.5 days across all groups, one missed
proposals = [(NOW - d * 86400 + rnd.randint(0, 86000), grp) for d, grp in
             [(29, "rocketpool-1"), (27, "rocketpool-2"), (24, "rocketpool-1"), (21, "hyperdrive"),
              (18, "rocketpool-1"), (16, "rocketpool-2"), (12, "rocketpool-1"), (9, "rocketpool-2"),
              (5, "rocketpool-1"), (3, "rocketpool-2"), (0.6, "rocketpool-1")]]
for k, (ts, grp) in enumerate(proposals):
    slot = (ts - 1606824023) // 12
    base = groups[grp][2]
    if k == 4:
        db.execute("INSERT INTO proposals(slot, ts, grp, validator_index, status) VALUES (?,?,?,?,?)",
                   (slot, ts, grp, base + 3, "missed"))
        db.execute("INSERT INTO incidents(key, severity, title, opened, closed, last_notified, details) "
                   "VALUES (?,?,?,?,?,?,?)", (f"proposal:{grp}", "critical",
                                              f"{grp}: MISSED block proposal (validator {base + 3}, slot {slot})",
                                              ts, ts, ts, ""))
        continue
    cl = rnd.randint(28, 42) * 10**6
    el = int(rnd.lognormvariate(math.log(0.035), 0.6) * GWEI)
    db.execute("INSERT INTO proposals VALUES (?,?,?,?,?,?,?,?)",
               (slot, ts, grp, base + rnd.randint(0, groups[grp][0] - 1), "proposed", cl, el, "MEV"))
# ---------------------------------------------------------------- inventory, drive health, journal
inventories = {
    "node-a": {"os": "Debian GNU/Linux 12 (bookworm)", "kernel": "6.1.0-28-amd64", "cpus": "16",
               "memory": "64 GiB", "hardware": "ASUS NUC 14 Pro", "bios": "0049 (05/14/2025)"},
    "validators": {"os": "Debian GNU/Linux 12 (bookworm)", "kernel": "6.1.0-28-amd64", "cpus": "4",
                   "memory": "8 GiB", "hardware": "QEMU Standard PC (Q35 + ICH9, 2009)"},
    "node-b": {"os": "Ubuntu 22.04.5 LTS", "kernel": "5.15.0-130-generic", "cpus": "8", "memory": "32 GiB",
               "hardware": "Intel NUC12WSHi7", "bios": "WSADL357.0088 (08/27/2024)"},
}
for host, inv in inventories.items():
    store.set(f"inventory:{host}", inv)
drives = {"node-a": [("nvme0", "Samsung SSD 990 PRO 4TB", 4.0, 0.3, 6210, 98.4),
                     ("nvme1", "WD_BLACK SN850X 8000GB", 2.0, 0.2, 3020, 41.7)],
          "node-b": [("nvme0", "Samsung SSD 980 PRO 2TB", 23.0, 0.9, 19870, 612.3)]}
for host, items in drives.items():
    for disk, model, wear, delta, hours, written in items:
        for ts, w, h, tb in ((NOW - 30 * 86400, wear - delta, hours - 720, written * 0.95),
                             (NOW - 3600, wear, hours, written)):
            store.add_disk_health(ts, host, disk, {"model": model, "wear_pct": w, "spare_pct": 100.0,
                                                   "media_errors": 0, "power_on_hours": h, "written_tb": tb,
                                                   "critical_warning": 0})
store.add_journal(NOW - 6 * 86400 + 4000, "version", "consensus client Lighthouse/v6.0.1 → Lighthouse/v7.0.1",
                  host="node-b")
store.add_journal(NOW - 5 * 86400 + 900, "inventory", "kernel: 6.1.0-27-amd64 → 6.1.0-28-amd64", host="node-a")
store.add_journal(NOW - 5 * 86400 + 600, "reboot", "machine restarted", host="node-a")
store.add_journal(NOW - 4 * 86400 + 9 * 3600 + 1800, "note", "Cleaned the fan and the heatsink, iowait spike was "
                  "a backup job, moved it to the night", host="node-b", source="manual")
store.add_journal(NOW - 2 * 86400 + 7000, "config", "config rocketpool:mevBoost.relays: flashbots, ultrasound → "
                  "flashbots, ultrasound, titan", host="node-a")
store.add_journal(NOW - 2 * 86400 + 7000, "config", "container rocketpool_mev-boost: flashbots/mev-boost:1.8 → "
                  "flashbots/mev-boost:1.9", host="node-a")
store.add_journal(NOW - 5 * 3600, "validator", "validator 200017: active_exiting → exited_unslashed",
                  host="rocketpool-2")
db.commit()

text, html = build_report(store, cfg, NOW)
note = ("Example report: generic names and synthetic figures (30 days of history), "
        "rendered by scripts/make_example_report.py.")
out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, "example-report.txt"), "w", encoding="utf-8") as f:
    f.write(f"{note}\n\n{text}\n")
with open(os.path.join(out, "example-report.html"), "w", encoding="utf-8") as f:
    f.write(f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Example daily report</title></head>"
            f"<body><p style='color:#5f6368;font-family:Arial'><i>{note}</i></p>{html}</body></html>\n")
print(text)
