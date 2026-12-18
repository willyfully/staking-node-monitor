"""Daily report: 24h / 7d / 30d statistics, rendered as plain text and HTML."""

import html
import json
import time

from .incidents import fmt_duration
from . import timeutil
from .validators import SLASHED, status_bucket

WINDOWS = [("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400)]
KIND_LABEL = {"cc": "Consensus", "ec": "Execution"}


def _p95(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]


def client_stats(store, client, kind, start, end):
    rows = store.q("SELECT ok, lag, peers FROM client_samples "
                   "WHERE client=? AND kind=? AND ts>=? AND ts<=?", (client, kind, start, end))
    st = {"samples": len(rows)}
    if rows:
        st["availability"] = 100.0 * sum(r["ok"] for r in rows) / len(rows)
        peers = [r["peers"] for r in rows if r["peers"] is not None]
        st["avg_peers"] = sum(peers) / len(peers) if peers else None
        st["min_peers"] = min(peers) if peers else None
        lags = [r["lag"] for r in rows if r["lag"] is not None]
        st["avg_lag"] = sum(lags) / len(lags) if lags else None
        st["p95_lag"] = _p95(lags)
    incs = store.q("SELECT opened, closed FROM incidents WHERE key=? AND opened<? "
                   "AND (closed IS NULL OR closed>=?)", (f"client:{client}:{kind}", end, start))
    downs = [min(i["closed"] or end, end) - max(i["opened"], start) for i in incs]
    st["incidents"] = len(incs)
    st["downtime"] = sum(downs)
    st["longest"] = max(downs) if downs else 0
    return st


def group_stats(store, grp, start, end):
    r = store.q("SELECT SUM(actual_gwei) act, SUM(ideal_gwei) ide, COUNT(active) n FROM epochs "
                "WHERE grp=? AND ts>=? AND ts<=?", (grp, start, end))[0]
    st = {"epochs": r["n"] or 0}
    duties = missed = 0
    for row in store.q("SELECT active, missed, missed_chain FROM epochs WHERE grp=? AND ts>=? AND ts<=? "
                       "AND active IS NOT NULL", (grp, start, end)):
        raw = row["missed_chain"] if row["missed_chain"] is not None else row["missed"]
        duties += row["active"]
        missed += len(json.loads(raw or "[]"))
    if duties:
        st["attestation_rate"] = 100.0 * (duties - missed) / duties
        st["missed"] = missed
    if r["ide"]:
        st["effectiveness"] = 100.0 * r["act"] / r["ide"]
    if r["act"] is not None:
        st["rewards_eth"] = r["act"] / 1e9
    props = store.q("SELECT status, COUNT(*) c, SUM(COALESCE(cl_gwei, 0) + COALESCE(el_gwei, 0)) r "
                    "FROM proposals WHERE grp=? AND ts>=? AND ts<=? GROUP BY status", (grp, start, end))
    st["block_rewards_eth"] = sum((p["r"] or 0) for p in props if p["status"] == "proposed") / 1e9
    st["proposed"] = sum(p["c"] for p in props if p["status"] == "proposed")
    st["missed_proposals"] = sum(p["c"] for p in props if p["status"] == "missed")
    # Rewards missed: attestation rewards not earned (ideal - actual, penalties included) and an
    # estimate for missed blocks (average reward of the blocks proposed in the last 90 days).
    if r["ide"]:
        st["missed_att_eth"] = max(0, r["ide"] - r["act"]) / 1e9
    st["missed_blocks_eth"] = st["missed_proposals"] * average_block_reward(store, end)
    return st


DEFAULT_BLOCK_REWARD_ETH = 0.04  # used until a block of yours has been proposed


def average_block_reward(store, end):
    row = store.q("SELECT AVG(COALESCE(cl_gwei, 0) + COALESCE(el_gwei, 0)) a, COUNT(*) n FROM proposals "
                  "WHERE status='proposed' AND cl_gwei IS NOT NULL AND ts>=? AND ts<=?",
                  (end - 90 * 86400, end))[0]
    return row["a"] / 1e9 if row["n"] else DEFAULT_BLOCK_REWARD_ETH


def host_stats(store, host, start, end):
    rows = store.q("SELECT * FROM host_samples WHERE host=? AND ts>=? AND ts<=?", (host, start, end))
    st = {"samples": len(rows)}
    if rows:
        st["reachable"] = 100.0 * sum(r["reachable"] for r in rows) / len(rows)

    def col(name):
        return [r[name] for r in rows if r[name] is not None]
    for name in ("cpu_pct", "iowait_pct", "disk_util_pct"):
        vals = col(name)
        st[f"avg_{name}"] = sum(vals) / len(vals) if vals else None
        st[f"p95_{name}"] = _p95(vals)
    for name in ("mem_pct", "swap_pct", "cpu_temp", "disk_temp"):
        vals = col(name)
        st[f"p95_{name}"] = _p95(vals)
        st[f"max_{name}"] = max(vals) if vals else None
    offs = [abs(v) * 1000 for v in col("clock_offset")]
    st["max_offset_ms"] = max(offs) if offs else None
    st["incidents"] = store.q("SELECT COUNT(*) n FROM incidents WHERE key LIKE ? AND key NOT LIKE ? "
                              "AND opened>=? AND opened<=?",
                              (f"host:{host}:%", "%:reboot", start, end))[0]["n"]
    return st


def disk_forecast(store, host, now):
    """Per mount: current usage, growth over 7 days, days until full."""
    out = []
    mounts = store.q("SELECT DISTINCT mount FROM host_disks WHERE host=? AND ts>=?", (host, now - 86400))
    for m in mounts:
        rows = store.q("SELECT ts, size, avail, used_pct FROM host_disks WHERE host=? AND mount=? "
                       "AND ts>=? AND ts<=? ORDER BY ts", (host, m["mount"], now - 7 * 86400, now))
        if not rows:
            continue
        first, last = rows[0], rows[-1]
        d = {"mount": m["mount"], "used_pct": last["used_pct"], "free_gb": last["avail"] / 1e9,
             "size_gb": last["size"] / 1e9, "growth_gb_day": None, "days_to_full": None}
        span = last["ts"] - first["ts"]
        if span >= 6 * 3600:
            growth = (first["avail"] - last["avail"]) / span * 86400 / 1e9
            d["growth_gb_day"] = growth
            if growth > 0.01:
                d["days_to_full"] = d["free_gb"] / growth
        out.append(d)
    return out


def inventory_line(inv):
    parts = [inv.get("os"), f"kernel {inv['kernel']}" if inv.get("kernel") else None,
             f"{inv['cpus']} CPUs" if inv.get("cpus") else None,
             f"{inv['memory']} RAM" if inv.get("memory") else None, inv.get("hardware"),
             f"BIOS {inv['bios']}" if inv.get("bios") else None]
    return " · ".join(p for p in parts if p)


def drive_health(store, host, now):
    """Latest health snapshot per drive (last 2 days) with the wear increase over 30 days."""
    out = []
    disks = store.q("SELECT DISTINCT disk FROM disk_health WHERE host=? AND ts>=?", (host, now - 2 * 86400))
    for row in disks:
        disk = row["disk"]
        last = store.q("SELECT * FROM disk_health WHERE host=? AND disk=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                       (host, disk, now))[0]
        old = store.q("SELECT ts, wear_pct, media_errors FROM disk_health WHERE host=? AND disk=? AND ts>=? "
                      "ORDER BY ts LIMIT 1", (host, disk, now - 30 * 86400))
        d = dict(last)
        d["wear_delta"] = d["since"] = d["media_delta"] = None
        if old and last["ts"] - old[0]["ts"] >= 86400:  # compare over at least one day of history
            d["since"] = old[0]["ts"]
            if d["wear_pct"] is not None and old[0]["wear_pct"] is not None:
                d["wear_delta"] = d["wear_pct"] - old[0]["wear_pct"]
            if d["media_errors"] is not None and old[0]["media_errors"] is not None:
                d["media_delta"] = d["media_errors"] - old[0]["media_errors"]
        out.append(d)
    return out


def _drive_line(d):
    parts = []
    if d["healthy"] is not None:
        parts.append("SMART OK" if d["healthy"] else "SMART FAILED")
    if d["wear_pct"] is not None:
        delta = ""
        if d.get("since") is not None and d.get("wear_delta") is not None:
            delta = f" ({d['wear_delta']:+.0f} pt since {timeutil.fmt(d['since'], '%Y-%m-%d')})"
        parts.append(f"wear {d['wear_pct']:.0f}%{delta}")
    if d["spare_pct"] is not None:
        parts.append(f"spare {d['spare_pct']:.0f}%")
    if d["media_errors"] is not None:
        new = f", +{d['media_delta']} since {timeutil.fmt(d['since'], '%Y-%m-%d')}" if d.get("media_delta") else ""
        parts.append(f"{d['media_errors']} media errors{new}")
    if d["power_on_hours"] is not None:
        parts.append(f"{d['power_on_hours']:,} h powered on".replace(",", " "))
    if d["written_tb"] is not None:
        parts.append(f"{d['written_tb']:.0f} TB written")
    model = f" ({d['model']})" if d.get("model") else ""
    return f"Drive {d['disk']}{model}: " + (", ".join(parts) or "no SMART data")


def _trend(day, week, higher_is_better=True, relative=False):
    """▲ better / ▼ worse / = stable. Percent-of-success rows (availability, attestation rate,
    effectiveness) move on 0.05 points; measured quantities (lag, peers, resources) only when
    they change by more than 10% and at least 1 unit, so noise does not flip the arrow."""
    if day is None or week is None:
        return ""
    diff = day - week
    tolerance = max(1.0, 0.1 * abs(week)) if relative else 0.05
    if abs(diff) < tolerance:
        return "="
    better = diff > 0 if higher_is_better else diff < 0
    return "▲" if better else "▼"


def _pct(v):
    return "n/a" if v is None else f"{v:.2f}%"


def _num(v, fmt="{:.0f}"):
    return "n/a" if v is None else fmt.format(v)


def build_report(store, cfg, now=None):
    now = now or int(time.time())
    _TH["th"] = cfg.thresholds
    clients_table = []
    for c in cfg.clients:
        for kind in ("ec", "cc"):
            stats = {w: client_stats(store, c.name, kind, now - s, now) for w, s in WINDOWS}
            last = store.q("SELECT version, ok, problems FROM client_samples WHERE client=? "
                           "AND kind=? ORDER BY ts DESC LIMIT 1", (c.name, kind))
            clients_table.append({"name": f"{c.name} ({c.role}) {KIND_LABEL[kind]}", "kind": kind,
                                  "stats": stats, "last": dict(last[0]) if last else None})

    hosts_table = []
    for h in cfg.hosts:
        stats = {w: host_stats(store, h.name, now - s, now) for w, s in WINDOWS}
        inv = store.get(f"inventory:{h.name}") or {}
        line = inventory_line(inv)
        if h.container_of:
            line = f"container on {h.container_of}" + (f" · {line}" if line else "")
        containers = sorted((k[len("container "):], v) for k, v in inv.items() if k.startswith("container "))
        settings = sum(1 for k in inv if k.startswith("config "))
        hosts_table.append({"containers": containers, "settings": settings,
                            "name": h.name, "stats": stats, "disks": disk_forecast(store, h.name, now),
                            "inventory": line, "drives": drive_health(store, h.name, now)})

    missed_total = {w: 0.0 for w, _ in WINDOWS}
    groups_table = []
    for g in cfg.groups:
        vals = store.validators(g.name)
        counts = {}
        for v in vals:
            b = status_bucket(v["status"]) if v["status"] != "not_deposited" else "not deposited"
            counts[b] = counts.get(b, 0) + 1
        slashed = sum(1 for v in vals if v["status"] in SLASHED)
        stats = {w: group_stats(store, g.name, now - s, now) for w, s in WINDOWS}
        groups_table.append({"name": g.name, "counts": counts, "slashed": slashed, "stats": stats})
        for w, _ in WINDOWS:
            missed_total[w] += (stats[w].get("missed_att_eth") or 0) + (stats[w].get("missed_blocks_eth") or 0)

    day_ago = now - 86400
    incidents = store.q("SELECT * FROM incidents WHERE opened>=? OR closed IS NULL OR closed>=? "
                        "ORDER BY opened", (day_ago, day_ago))
    # expected checks since the start of the window, or since the first check if more recent
    first = store.q("SELECT MIN(ts) t FROM client_samples")[0]["t"]
    span = now - max(day_ago, first) if first else 0
    expected = span / cfg.check_interval
    got = store.q("SELECT COUNT(DISTINCT ts) n FROM client_samples WHERE ts>=?", (day_ago,))[0]["n"]
    coverage = min(100.0, 100.0 * got / expected) if expected else None

    open_incs = store.open_incidents()
    if open_incs:
        worst = "critical" if any(i["severity"] == "critical" for i in open_incs) else "warning"
        headline = f"{len(open_incs)} open incident(s), worst: {worst}"
    else:
        headline = "All good: no open incidents"
    journal = collapse_journal([dict(r) for r in store.journal(now - 7 * 86400, now)])
    data = {"journal": journal, "headline": headline, "now": now, "clients": clients_table, "hosts": hosts_table, "missed_total": missed_total, "groups": groups_table,
            "incidents": [dict(i) for i in incidents],
            "coverage": coverage, "explorer": cfg.explorer_url,
            "thresholds": threshold_lines(cfg)}
    return render_text(data), render_html(data)


def threshold_lines(cfg):
    """The alert thresholds in force, grouped, in plain words."""
    t = cfg.thresholds
    n_client = t.fail_checks_before_alert * cfg.check_interval
    n_host = t.host_checks_before_alert * cfg.check_interval
    return [
        ("Clients", [
            f"Consensus: head more than {t.cc_max_head_lag_slots} slots behind, fewer than "
            f"{t.cc_min_peers} peers, syncing, optimistic or execution client offline",
            f"Execution: latest block older than {t.ec_max_head_age_seconds}s, fewer than "
            f"{t.ec_min_peers} peers, or syncing",
            (f"Alert after {t.fail_checks_before_alert} failed checks in a row (~{n_client // 60} min)"
             if t.fail_checks_before_alert > 1 else "Alert at the first failed check (checks every "
             f"{cfg.check_interval} s)"),
        ]),
        ("Machines", [
            f"Disk space: warning at {t.disk_warning_pct:.0f}%, critical at {t.disk_critical_pct:.0f}%",
            f"Memory above {t.mem_max_pct:.0f}%, swap above {t.swap_max_pct:.0f}%",
            f"CPU iowait above {t.iowait_max_pct:.0f}%, disk I/O busy above {t.disk_util_max_pct:.0f}%, "
            f"load above {t.load_per_cpu_max:g} per CPU",
            f"CPU above {t.cpu_temp_max_c:.0f}°C, disk above {t.disk_temp_max_c:.0f}°C",
            f"Drive worn above {t.disk_wear_warning_pct:.0f}%, spare blocks below 10%, NVMe critical warning, "
            "new media errors; failed SMART health check: critical",
            f"Clock offset above {t.clock_max_offset_ms:.0f} ms or clock not synchronised",
            f"Alert after {t.host_checks_before_alert} checks in a row (~{n_host // 60} min)",
        ]),
        ("Validators", [
            ("Alert as soon as a validator misses an attestation"
             if t.missed_epochs_before_alert <= 1 else
             f"Offline after {t.missed_epochs_before_alert} missed attestations in a row; "
             "isolated misses are only reported here")
            + f"; one message per epoch with newly missing validators; resolved after "
            f"{t.clean_epochs_to_resolve} epoch(s) with every validator attesting",
            "Missed block proposal or slashing: critical alert",
        ]),
        ("Reminders", [
            f"Critical alerts repeated every {t.reminder_hours:g} h while they last"
            if t.reminder_hours else "Critical alerts are not repeated",
        ]),
    ]


def _ts(ts):
    return timeutil.fmt(ts)


CLIENT_LEGEND = [
    "Availability: share of checks with no problem. Head lag: slots between the clock and the",
    "consensus client's head. Head age: age of the latest block seen by the execution client.",
    "avg = average, p95 = value not exceeded 95% of the time, min = lowest value.",
]
VALIDATOR_LEGEND = [
    "Attestation rate: share of attestations included in time. Effectiveness: rewards earned",
    "compared with the maximum possible. Rewards are in ETH. Missed rewards: attestation rewards",
    "not earned (including penalties), and missed blocks valued at your average block reward.",
]


_TH = {"th": None}  # thresholds of the report being built


def _flags(rows, stats, rules):
    """Turn (label, values, trend) rows into (label, values, trend, flags): flags[i] is True when
    the value of window i crosses an alert threshold. rules: {label prefix: predicate(stats)}."""
    out = []
    for label, vals, trend in rows:
        rule = next((r for prefix, r in rules.items() if label.startswith(prefix)), None)
        flags = []
        for w, _ in WINDOWS:
            try:
                flags.append(bool(rule and rule(stats[w])))
            except (TypeError, KeyError):  # missing value
                flags.append(False)
        out.append((label, vals, trend, flags))
    return out


def _client_rows(c):
    s = {w: c["stats"][w] for w, _ in WINDOWS}
    lag = "Head lag slots (avg / p95)" if c["kind"] == "cc" else "Head age s (avg / p95)"
    rows = [
        ("Availability %", [_num(s[w].get("availability"), "{:.2f}") for w, _ in WINDOWS],
         _trend(s["24h"].get("availability"), s["7d"].get("availability"))),
        (lag, [_pair(s[w].get("avg_lag"), s[w].get("p95_lag"), "{:.1f}" if c["kind"] == "cc" else "{:.0f}")
               for w, _ in WINDOWS],
         _trend(s["24h"].get("p95_lag"), s["7d"].get("p95_lag"), higher_is_better=False, relative=True)),
        ("Peers (avg / min)", [_pair(s[w].get("avg_peers"), s[w].get("min_peers")) for w, _ in WINDOWS],
         _trend(s["24h"].get("avg_peers"), s["7d"].get("avg_peers"), relative=True)),
        ("Incidents", [str(s[w]["incidents"]) for w, _ in WINDOWS], ""),
        ("Downtime min (total / longest)",
         [_pair(s[w]["downtime"] / 60, s[w]["longest"] / 60) for w, _ in WINDOWS], ""),
    ]
    th = _TH["th"]
    cc = c["kind"] == "cc"
    rules = {
        "Availability": lambda x: x["availability"] < 99,
        "Head lag": lambda x: x["p95_lag"] > th.cc_max_head_lag_slots,
        "Head age": lambda x: x["p95_lag"] > th.ec_max_head_age_seconds,
        "Peers": lambda x: x["avg_peers"] < (th.cc_min_peers if cc else th.ec_min_peers),
    }
    return _flags(rows, s, rules)


def _group_rows(g):
    s = {w: g["stats"][w] for w, _ in WINDOWS}
    rows = [
        ("Attestation rate %", [_num(s[w].get("attestation_rate"), "{:.2f}") for w, _ in WINDOWS],
         _trend(s["24h"].get("attestation_rate"), s["7d"].get("attestation_rate"))),
        ("Missed attestations", [_num(s[w].get("missed")) for w, _ in WINDOWS], ""),
        ("Effectiveness %", [_num(s[w].get("effectiveness"), "{:.2f}") for w, _ in WINDOWS],
         _trend(s["24h"].get("effectiveness"), s["7d"].get("effectiveness"))),
        ("Attestation rewards ETH", [_num(s[w].get("rewards_eth"), "{:.5f}") for w, _ in WINDOWS], ""),
        ("Blocks (proposed / missed)",
         [f"{s[w]['proposed']} / {s[w]['missed_proposals']}" for w, _ in WINDOWS], ""),
        ("Block rewards ETH", [_num(s[w].get("block_rewards_eth"), "{:.5f}") for w, _ in WINDOWS], ""),
        ("Missed rewards ETH (attest.)", [_num(s[w].get("missed_att_eth"), "{:.5f}") for w, _ in WINDOWS],
         _trend(_per_epoch(s["24h"], "missed_att_eth"), _per_epoch(s["7d"], "missed_att_eth"),
                higher_is_better=False, relative=True)),
        ("Missed rewards ETH (blocks est.)", [_num(s[w].get("missed_blocks_eth"), "{:.5f}") for w, _ in WINDOWS],
         ""),
    ]
    th = _TH["th"]
    rules = {
        "Attestation rate": lambda x: x["attestation_rate"] < th.attestation_rate_min_pct,
        "Blocks (proposed / missed)": lambda x: x["missed_proposals"] > 0,
    }
    return _flags(rows, s, rules)


def _per_epoch(stats, key):
    """Amount per epoch actually recorded, so 24h compares with 7d even with less than 7 days of
    history; in gwei so that the 'at least 1 unit' rule of _trend is meaningful."""
    value, epochs = stats.get(key), stats.get("epochs")
    return None if value is None or not epochs else value / epochs * 1e9


def _pair(a, b, fmt_a="{:.0f}"):
    return "n/a" if a is None and b is None else f"{_num(a, fmt_a)} / {_num(b)}"


HOST_LEGEND = [
    "CPU: share of CPU time busy. iowait: share of CPU time waiting for the disks.",
    "Disk I/O busy: share of time the busiest disk is working. Disk temp: hottest disk.",
    "avg = average, p95 = value not exceeded 95% of the time, max = highest value.",
]


def _host_rows(h):
    s = {w: h["stats"][w] for w, _ in WINDOWS}
    container = h["inventory"].startswith("container on ")

    def pair(first, second):
        return [_pair(s[w].get(first), s[w].get(second)) for w, _ in WINDOWS]

    def trend(key):
        return _trend(s["24h"].get(key), s["7d"].get(key), higher_is_better=False, relative=True)
    rows = [
        ("CPU % (avg / p95)", pair("avg_cpu_pct", "p95_cpu_pct"), trend("p95_cpu_pct")),
        ("iowait % (avg / p95)", pair("avg_iowait_pct", "p95_iowait_pct"), trend("p95_iowait_pct")),
        ("Disk I/O busy % (avg / p95)", pair("avg_disk_util_pct", "p95_disk_util_pct"),
         trend("p95_disk_util_pct")),
        ("Memory used % (p95 / max)", pair("p95_mem_pct", "max_mem_pct"), trend("p95_mem_pct")),
        ("Swap used % (p95 / max)", pair("p95_swap_pct", "max_swap_pct"), trend("p95_swap_pct")),
    ] + ([] if container else [
        ("CPU temp °C (p95 / max)", pair("p95_cpu_temp", "max_cpu_temp"), trend("p95_cpu_temp")),
        ("Disk temp °C (p95 / max)", pair("p95_disk_temp", "max_disk_temp"), trend("p95_disk_temp")),
    ]) + [
        ("Clock offset ms (max)", [_num(s[w].get("max_offset_ms")) for w, _ in WINDOWS], ""),
        ("Exporter reachable %", [_num(s[w].get("reachable"), "{:.2f}") for w, _ in WINDOWS], ""),
        ("Incidents", [str(s[w]["incidents"]) for w, _ in WINDOWS], ""),
    ]
    th = _TH["th"]
    rules = {
        "iowait": lambda x: x["p95_iowait_pct"] >= th.iowait_max_pct,
        "Disk I/O busy": lambda x: x["p95_disk_util_pct"] >= th.disk_util_max_pct,
        "Memory used": lambda x: x["p95_mem_pct"] >= th.mem_max_pct,
        "Swap used": lambda x: x["p95_swap_pct"] >= th.swap_max_pct,
        "CPU temp": lambda x: x["max_cpu_temp"] >= th.cpu_temp_max_c,
        "Disk temp": lambda x: x["max_disk_temp"] >= th.disk_temp_max_c,
        "Clock offset": lambda x: x["max_offset_ms"] >= th.clock_max_offset_ms,
        "Exporter reachable": lambda x: x["reachable"] < 99,
    }
    return _flags(rows, s, rules)


def _disk_alert(d):
    return d["used_pct"] >= _TH["th"].disk_warning_pct


def _drive_alert(d):
    th = _TH["th"]
    return bool((d["healthy"] is not None and not d["healthy"])
                or (d["wear_pct"] or 0) >= th.disk_wear_warning_pct
                or (d["spare_pct"] is not None and d["spare_pct"] < 10)
                or (d.get("media_delta") or 0) > 0       # new media errors in the last 30 days
                or (d.get("critical_warning") or 0) > 0)


def _disk_line(d):
    growth = "n/a" if d["growth_gb_day"] is None else f"{d['growth_gb_day']:+.1f} GB/day"
    if d["days_to_full"] is None:
        full = ""
    elif d["days_to_full"] > 3650:
        full = ", full in more than 10 years"
    else:
        full = f", full in ~{d['days_to_full']:.0f} days"
    name = "Disk (system, /)" if d["mount"] == "/" else f"Disk {d['mount']}"
    return (f"{name}: {d['used_pct']:.0f}% used, {d['free_gb']:.0f} of {d['size_gb']:.0f} GB free, "
            f"growth {growth} over 7 days{full}")


def _counts(g):
    order = ["active", "pending", "exited", "not deposited", "unknown"]
    parts = [f"{g['counts'][k]} {k}" for k in order if g["counts"].get(k)]
    if g["slashed"]:
        parts.append(f"{g['slashed']} SLASHED")
    return ", ".join(parts) or "no validators found"


def _incident_line(i, now):
    end = i["closed"]
    dur = fmt_duration((end or now) - i["opened"])
    state = "ongoing" if end is None else f"lasted {dur}"
    if end is not None and end == i["opened"]:
        state = "event"
    return f"{_ts(i['opened'])} [{i['severity']}] {i['title']} ({state})"


def _missed_total_line(totals):
    return ("Missed rewards, all groups: " +
            " · ".join(f"{w} {totals[w]:.5f}" for w, _ in WINDOWS) + " ETH")


def configuration_text(store, cfg, now=None):
    """Full configuration of every machine (inventory, client settings with secrets already
    masked by the collector, containers) as plain text, for the report's attachment."""
    now = now or int(time.time())
    lines = [f"Configuration — {timeutil.fmt(now)}",
             "Secrets (passwords, keys, tokens, webhooks) are never collected: shown as <set>/<empty>.", ""]
    for h in cfg.hosts:
        inv = store.get(f"inventory:{h.name}") or {}
        if not inv:
            continue
        lines += [f"=== host {h.name}" + (f" (container on {h.container_of})" if h.container_of else ""), ""]
        machine = {k: v for k, v in inv.items() if not k.startswith(("config ", "container "))}
        if machine:
            lines.append("[machine]")
            lines += [f"{k} = {v}" for k, v in sorted(machine.items())] + [""]
        containers = {k[len("container "):]: v for k, v in inv.items() if k.startswith("container ")}
        if containers:
            lines.append("[containers]")
            lines += [f"{k} = {v}" for k, v in sorted(containers.items())] + [""]
        sources = {}
        for k, v in inv.items():
            if k.startswith("config "):
                source, _, key = k[len("config "):].partition(":")
                sources.setdefault(source, {})[key] = v
        for source in sorted(sources):
            lines.append(f"[{source}]")
            lines += [f"{k} = {v}" for k, v in sorted(sources[source].items())] + [""]
    return "\n".join(lines) + "\n"


def collapse_journal(entries, keep=4):
    """Many configuration changes recorded at once (a client stack upgrade) become one line
    with a few examples; `--journal` prints them all."""
    out, i = [], 0
    while i < len(entries):
        j = entries[i]
        k = i
        while (k + 1 < len(entries) and entries[k + 1]["category"] == "config" == j["category"]
               and entries[k + 1]["host"] == j["host"] and abs(entries[k + 1]["ts"] - j["ts"]) <= 120):
            k += 1
        batch = entries[i:k + 1]
        if len(batch) > keep + 1:
            versions = [b for b in batch if b["text"].endswith(tuple("0123456789")) and "version" in b["text"]]
            examples = (versions + [b for b in batch if b not in versions])[:keep]
            text = (f"{len(batch)} configuration changes, e.g. "
                    + "; ".join(e["text"].replace("config ", "", 1) for e in examples)
                    + " (all: --journal)")
            out.append({**j, "text": text})
        else:
            out += batch
        i = k + 1
    return out


def _journal_line(j):
    who = f" {j['host']}:" if j["host"] else ""
    note = "NOTE" if j["source"] == "manual" else j["category"]
    return f"{_ts(j['ts'])} [{note}]{who} {j['text']}"


SYMBOLS_LEGEND = [
    "⚠ (bold red in the email): above an alert threshold, see Alert thresholds below.",
    "Trend: last 24h compared with the 7-day value (▲ better, ▼ worse, = stable).",
]


def render_text(d):
    width = 34
    header = f"{'':{width}} {'24h':>10} {'7d':>10} {'30d':>10}  trend"

    def rows(builder):
        return [f"  {label:{width - 2}} {vals[0]:>10} {vals[1]:>10} {vals[2]:>10}  {trend}"
                + ("  ⚠" if any(flags) else "") for label, vals, trend, flags in builder]

    def title(name):
        return [name, "=" * len(header)]

    out = [f"Daily report — {_ts(d['now'])}", ("⚠ " if "critical" in d["headline"] else "") + d["headline"]]
    if d["coverage"] is not None:
        out.append(f"Monitor coverage (24h): {d['coverage']:.1f}% of expected checks")
    out += ["⚠ = above an alert threshold (explanations at the end)", ""]

    out += title("VALIDATORS")
    if d["groups"]:
        out += [_missed_total_line(d["missed_total"]), ""]
    for g in d["groups"]:
        out += [f"{g['name']}: {_counts(g)}", header] + rows(_group_rows(g)) + [""]

    out += title("CLIENTS")
    for c in d["clients"]:
        out.append(c["name"])
        if c["last"] and not c["last"]["ok"]:
            out.append(f"  ⚠ NOW FAILING: {c['last']['problems']}")
        if c["last"] and c["last"]["version"]:
            out.append(f"  {c['last']['version']}")
        out += [header] + rows(_client_rows(c)) + [""]

    if d["hosts"]:
        out += title("MACHINES")
        for h in d["hosts"]:
            out.append(f"host {h['name']}")
            if h["inventory"]:
                out.append(f"  {h['inventory']}")
            out += [f"  {'⚠ ' if _disk_alert(x) else ''}{_disk_line(x)}" for x in h["disks"]]
            out += [f"  {'⚠ ' if _drive_alert(x) else ''}{_drive_line(x)}" for x in h["drives"]]
            out += [header] + rows(_host_rows(h)) + [""]

    configured = [h for h in d["hosts"] if h["containers"] or h["settings"]]
    if configured:
        out += title("CONFIGURATION")
        for h in configured:
            out.append(f"host {h['name']}: {h['settings']} settings, {len(h['containers'])} containers"
                       " (full configuration attached)")
            out += [f"  {name}: {image}" for name, image in h["containers"]]
        out.append("")

    out += title("EXPLANATIONS")
    out += ["Validators"] + [f"  {x}" for x in VALIDATOR_LEGEND]
    out += ["Clients"] + [f"  {x}" for x in CLIENT_LEGEND]
    if d["hosts"]:
        out += ["Machines"] + [f"  {x}" for x in HOST_LEGEND]
    out += ["Symbols"] + [f"  {x}" for x in SYMBOLS_LEGEND]
    out += ["", "Alert thresholds"]
    for name, lines in d["thresholds"]:
        out.append(f"  {name}")
        out += [f"    - {line}" for line in lines]
    out.append("")

    out += title("INCIDENTS (last 24h)")
    if d["incidents"]:
        out += [("⚠ " if i["severity"] == "critical" else "") + _incident_line(i, d["now"])
                for i in d["incidents"]]
    else:
        out.append("No incidents.")
    out += [""] + title("JOURNAL (last 7 days)")
    out += [_journal_line(j) for j in d["journal"][-60:]] or ["Nothing recorded."]
    if len(d["journal"]) > 60:
        out.append(f"(… {len(d['journal']) - 60} older entries: python3 -m node_monitor --journal 7)")
    return "\n".join(out)


RED = ";color:#d93025;font-weight:bold"


def _legend_html(lines):
    return ("<p style='color:#5f6368;font-size:13px;margin-top:0'>"
            + html.escape(" ".join(lines)) + "</p>")


def _table_html(rows):
    th = "".join(f"<th style='text-align:right;padding:4px 10px;width:90px'>{w}</th>" for w, _ in WINDOWS)
    body = ""
    for label, vals, trend, flags in rows:
        color = {"▲": "#188038", "▼": "#d93025"}.get(trend, "#5f6368")
        tds = "".join(f"<td style='text-align:right;padding:4px 10px;width:90px{RED if flag else ''}'>"
                      f"{html.escape(v)}</td>" for v, flag in zip(vals, flags))
        body += (f"<tr><td style='padding:4px 10px;width:200px'>{html.escape(label)}</td>{tds}"
                 f"<td style='color:{color};padding:4px 10px'>{trend}</td></tr>")
    return ("<table style='border-collapse:collapse;font-size:14px;margin-bottom:16px'>"
            f"<tr><th></th>{th}<th></th></tr>{body}</table>")


def render_html(d):
    e = html.escape
    grey = "color:#5f6368;font-size:13px"
    parts = [f"<div style='font-family:Arial,Helvetica,sans-serif;color:#202124'>"
             f"<h2>Daily report — {_ts(d['now'])}</h2><p style='font-weight:bold"
             f"{RED if 'critical' in d['headline'] else ''}'>{e(d['headline'])}</p>"]
    if d["coverage"] is not None:
        parts.append(f"<p style='{grey}'>Monitor coverage (24h): {d['coverage']:.1f}% of expected checks.</p>")
    parts.append(f"<p style='{grey}'>Values in <span style='color:#d93025;font-weight:bold'>bold red</span> "
                 "are above an alert threshold (explanations at the end).</p>")

    parts.append("<h3>Validators</h3>")
    if d["groups"]:
        parts.append(f"<p><b>{e(_missed_total_line(d['missed_total']))}</b></p>")
    for g in d["groups"]:
        parts.append(f"<b>{e(g['name'])}</b>: {e(_counts(g))}")
        parts.append(_table_html(_group_rows(g)))

    parts.append("<h3>Clients</h3>")
    for c in d["clients"]:
        parts.append(f"<b>{e(c['name'])}</b>")
        if c["last"] and c["last"]["version"]:
            parts.append(f" <span style='color:#5f6368'>{e(c['last']['version'])}</span>")
        if c["last"] and not c["last"]["ok"]:
            parts.append(f"<br><span style='{RED[1:]}'>Now failing: {e(c['last']['problems'])}</span>")
        parts.append(_table_html(_client_rows(c)))

    if d["hosts"]:
        parts.append("<h3>Machines</h3>")
        for h in d["hosts"]:
            parts.append(f"<b>host {e(h['name'])}</b>")
            if h["inventory"]:
                parts.append(f" <span style='color:#5f6368'>{e(h['inventory'])}</span>")
            lines = ([(_disk_line(x), _disk_alert(x)) for x in h["disks"]]
                     + [(_drive_line(x), _drive_alert(x)) for x in h["drives"]])
            if lines:
                parts.append("<ul style='margin:4px 0'>" + "".join(
                    f"<li style='{RED[1:] if alert else ''}'>{e(x)}</li>" for x, alert in lines) + "</ul>")
            parts.append(_table_html(_host_rows(h)))

    configured = [h for h in d["hosts"] if h["containers"] or h["settings"]]
    if configured:
        parts.append("<h3>Configuration</h3>")
        for h in configured:
            parts.append(f"<b>host {e(h['name'])}</b> <span style='color:#5f6368'>{h['settings']} settings, "
                         f"{len(h['containers'])} containers (full configuration attached)</span>"
                         "<ul style='margin:4px 0 12px 0;font-size:13px'>"
                         + "".join(f"<li>{e(n)}: {e(i)}</li>" for n, i in h["containers"]) + "</ul>")

    parts.append("<h3>Explanations</h3>")
    legends = [("Validators", VALIDATOR_LEGEND), ("Clients", CLIENT_LEGEND)]
    if d["hosts"]:
        legends.append(("Machines", HOST_LEGEND))
    legends.append(("Symbols", SYMBOLS_LEGEND))
    for name, lines in legends:
        parts.append(f"<p style='{grey};margin:4px 0'><b>{e(name)}.</b> {e(' '.join(lines))}</p>")
    parts.append("<p style='margin:12px 0 4px 0'><b>Alert thresholds</b></p>")
    for name, lines in d["thresholds"]:
        parts.append(f"<span style='{grey}'><b>{e(name)}</b></span><ul style='margin:2px 0 8px 0;{grey}'>"
                     + "".join(f"<li>{e(line)}</li>" for line in lines) + "</ul>")

    parts.append("<h3>Incidents (last 24h)</h3><ul>")
    if d["incidents"]:
        parts += [f"<li style='{RED[1:] if i['severity'] == 'critical' else ('font-weight:bold' if i['closed'] is None else '')}'>"
                  f"{e(_incident_line(i, d['now']))}</li>" for i in d["incidents"]]
    else:
        parts.append("<li>No incidents.</li>")
    parts.append("</ul><h3>Journal (last 7 days)</h3><ul>")
    parts += [f"<li>{e(_journal_line(j))}</li>" for j in d["journal"][-60:]] or ["<li>Nothing recorded.</li>"]
    parts.append("</ul></div>")
    return "".join(parts)
