"""Hourly aggregates of the per-minute samples, kept forever (raw samples are pruned)."""

import logging

log = logging.getLogger("node_monitor")

MAX_HOURS_PER_RUN = 48  # catch up on a long backlog over several checks


def _p95(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]


def _avg(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _max(values):
    values = [v for v in values if v is not None]
    return max(values) if values else None


def _min(values):
    values = [v for v in values if v is not None]
    return min(values) if values else None


def rollup(store, now):
    """Aggregate every complete hour not aggregated yet. Returns the number of hours done."""
    start = store.get("rollup_hour")
    if start is None:
        first = store.q("SELECT MIN(t) t FROM (SELECT MIN(ts) t FROM client_samples "
                        "UNION ALL SELECT MIN(ts) FROM host_samples)")[0]["t"]
        if first is None:
            return 0
        start = first - first % 3600
    done = 0
    hour = start
    while hour + 3600 <= now - 120 and done < MAX_HOURS_PER_RUN:
        _client_hour(store, hour)
        _host_hour(store, hour)
        hour += 3600
        done += 1
    store.set("rollup_hour", hour)
    return done


def _client_hour(store, hour):
    rows = store.q("SELECT client, kind, ok, lag, peers, version FROM client_samples "
                   "WHERE ts>=? AND ts<? ORDER BY ts", (hour, hour + 3600))
    groups = {}
    for r in rows:
        groups.setdefault((r["client"], r["kind"]), []).append(r)
    for (client, kind), rs in groups.items():
        lags = [r["lag"] for r in rs]
        peers = [r["peers"] for r in rs]
        version = next((r["version"] for r in reversed(rs) if r["version"]), None)
        store.db.execute("INSERT OR REPLACE INTO client_hourly VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (hour, client, kind, len(rs), sum(r["ok"] for r in rs), _avg(lags), _p95(lags),
                          _max(lags), _avg(peers), _min(peers), version))
    store.db.commit()


def _host_hour(store, hour):
    rows = store.q("SELECT * FROM host_samples WHERE ts>=? AND ts<?", (hour, hour + 3600))
    groups = {}
    for r in rows:
        groups.setdefault(r["host"], []).append(r)
    for host, rs in groups.items():
        def col(name):
            return [r[name] for r in rs]
        offsets = [abs(v) for v in col("clock_offset") if v is not None]
        store.db.execute(
            "INSERT OR REPLACE INTO host_hourly VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hour, host, len(rs), sum(r["reachable"] for r in rs),
             _avg(col("cpu_pct")), _p95(col("cpu_pct")), _avg(col("iowait_pct")), _p95(col("iowait_pct")),
             _avg(col("disk_util_pct")), _p95(col("disk_util_pct")),
             _avg(col("mem_pct")), _max(col("mem_pct")), _max(col("swap_pct")), _max(col("load1")),
             _avg(col("cpu_temp")), _max(col("cpu_temp")), _avg(col("disk_temp")), _max(col("disk_temp")),
             _max(offsets)))
    store.db.commit()
