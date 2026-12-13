"""Machine resources from Prometheus node_exporter (/metrics, plain text format)."""

import re

import requests

from .apis import ApiError

LINE_RE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)')
LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
WANTED = ("node_cpu_seconds_total", "node_load1", "node_memory_MemTotal_bytes",
          "node_memory_MemAvailable_bytes", "node_memory_SwapTotal_bytes", "node_memory_SwapFree_bytes",
          "node_filesystem_size_bytes", "node_filesystem_avail_bytes", "node_disk_io_time_seconds_total",
          "node_timex_sync_status", "node_timex_offset_seconds", "node_boot_time_seconds",
          "node_hwmon_temp_celsius", "node_hwmon_chip_names", "node_thermal_zone_temp",
          "smartmon_temperature_celsius_raw_value")
CPU_CHIPS = {"coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal"}
DISK_CHIPS = {"nvme", "drivetemp"}
CPU_ZONES = {"x86_pkg_temp", "cpu-thermal", "soc-thermal"}
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "vfat"}
DISK_RE = re.compile(r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|md\d+)$")


def parse_metrics(text):
    """Return {metric: [(labels_dict, value)]} for the metrics we use."""
    out = {}
    for line in text.splitlines():
        if not line or line[0] == "#" or not line.startswith(WANTED):
            continue
        m = LINE_RE.match(line)
        if not m or m.group(1) not in WANTED:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        labels = dict(LABEL_RE.findall(m.group(2) or ""))
        out.setdefault(m.group(1), []).append((labels, value))
    return out


def fetch(url, timeout=10):
    try:
        r = requests.get(url, timeout=timeout)
    except requests.RequestException as e:
        raise ApiError(f"{type(e).__name__}: {e}") from e
    if r.status_code != 200:
        raise ApiError(f"HTTP {r.status_code}")
    return parse_metrics(r.text)


def _one(m, name):
    vals = m.get(name)
    return vals[0][1] if vals else None


def snapshot(metrics, prev, now):
    """Turn raw metrics (+ the previous raw counters) into a sample. Rates need two scrapes."""
    s = {"reachable": True}
    cpu = {}
    for labels, v in metrics.get("node_cpu_seconds_total", []):
        cpu[labels.get("mode")] = cpu.get(labels.get("mode"), 0.0) + v
    s["ncpu"] = len({lbl.get("cpu") for lbl, _ in metrics.get("node_cpu_seconds_total", [])}) or None
    io = {lbl["device"]: v for lbl, v in metrics.get("node_disk_io_time_seconds_total", [])
          if DISK_RE.match(lbl.get("device", ""))}
    counters = {"ts": now, "cpu": cpu, "io": io}
    if prev and now > prev["ts"]:
        total = sum(cpu.values()) - sum(prev["cpu"].values())
        if total > 0:
            idle = cpu.get("idle", 0) - prev["cpu"].get("idle", 0)
            iowait = cpu.get("iowait", 0) - prev["cpu"].get("iowait", 0)
            s["iowait_pct"] = max(0.0, 100.0 * iowait / total)
            s["cpu_pct"] = max(0.0, 100.0 * (total - idle - iowait) / total)
        dt = now - prev["ts"]
        utils = [100.0 * (v - prev["io"][d]) / dt for d, v in io.items() if d in prev["io"]]
        if utils:
            s["disk_util_pct"] = min(100.0, max(utils))
    s["load1"] = _one(metrics, "node_load1")
    mt, ma = _one(metrics, "node_memory_MemTotal_bytes"), _one(metrics, "node_memory_MemAvailable_bytes")
    if mt and ma is not None:
        s["mem_pct"] = 100.0 * (mt - ma) / mt
    st, sf = _one(metrics, "node_memory_SwapTotal_bytes"), _one(metrics, "node_memory_SwapFree_bytes")
    s["swap_pct"] = 100.0 * (st - sf) / st if st else 0.0
    sync = _one(metrics, "node_timex_sync_status")
    s["time_synced"] = None if sync is None else bool(sync)
    s["clock_offset"] = _one(metrics, "node_timex_offset_seconds")
    s["boot_time"] = _one(metrics, "node_boot_time_seconds")
    s["cpu_temp"], s["disk_temps"] = temperatures(metrics)
    s["disk_temp"] = max(s["disk_temps"].values()) if s["disk_temps"] else None

    sizes = {(lbl.get("device"), lbl.get("mountpoint")): v for lbl, v in metrics.get("node_filesystem_size_bytes", [])
             if lbl.get("fstype") in REAL_FS}
    disks, seen = [], set()
    for lbl, avail in metrics.get("node_filesystem_avail_bytes", []):
        key = (lbl.get("device"), lbl.get("mountpoint"))
        if key not in sizes or lbl.get("device") in seen or not sizes[key]:
            continue
        seen.add(lbl.get("device"))
        disks.append({"mount": lbl.get("mountpoint"), "size": sizes[key], "avail": avail,
                      "used_pct": 100.0 * (sizes[key] - avail) / sizes[key]})
    s["disks"] = sorted(disks, key=lambda d: d["mount"])
    return s, counters


def temperatures(metrics):
    """CPU temperature (hottest CPU sensor) and {disk: temperature} from hwmon,
    thermal zones and the smartmon textfile collector."""
    names = {lbl.get("chip"): lbl.get("chip_name") for lbl, _ in metrics.get("node_hwmon_chip_names", [])}
    cpu, disks = [], {}
    for lbl, v in metrics.get("node_hwmon_temp_celsius", []):
        chip = lbl.get("chip", "")
        kind = names.get(chip) or chip.split("_")[0]
        if not 0 < v < 150:  # unplugged or bogus sensors
            continue
        if kind in CPU_CHIPS:
            cpu.append(v)
        elif kind in DISK_CHIPS:
            disk = re.sub(r"^(nvme_|platform_)", "", chip)
            disks[disk] = max(v, disks.get(disk, 0))
    if not cpu:
        cpu = [v for lbl, v in metrics.get("node_thermal_zone_temp", [])
               if lbl.get("type") in CPU_ZONES and 0 < v < 150]
    for lbl, v in metrics.get("smartmon_temperature_celsius_raw_value", []):
        disk = lbl.get("disk", "?").replace("/dev/", "")
        if 0 < v < 150:
            disks.setdefault(disk, v)
    return (max(cpu) if cpu else None), disks


def problems(s, th):
    """List of (severity, check_key, message)."""
    out = []
    if not s["reachable"]:
        return [("warning", "exporter", s.get("error", "node_exporter unreachable"))]
    for d in s["disks"]:
        if d["used_pct"] >= th.disk_critical_pct:
            out.append(("critical", f"disk:{d['mount']}", f"disk {d['mount']} {d['used_pct']:.0f}% full"))
        elif d["used_pct"] >= th.disk_warning_pct:
            out.append(("warning", f"disk:{d['mount']}", f"disk {d['mount']} {d['used_pct']:.0f}% full"))
    if (s.get("mem_pct") or 0) >= th.mem_max_pct:
        out.append(("warning", "memory", f"memory {s['mem_pct']:.0f}% used"))
    if (s.get("swap_pct") or 0) >= th.swap_max_pct:
        out.append(("warning", "swap", f"swap {s['swap_pct']:.0f}% used"))
    if (s.get("iowait_pct") or 0) >= th.iowait_max_pct:
        out.append(("warning", "iowait", f"CPU iowait {s['iowait_pct']:.0f}%"))
    if (s.get("disk_util_pct") or 0) >= th.disk_util_max_pct:
        out.append(("warning", "disk_util", f"disk I/O {s['disk_util_pct']:.0f}% busy"))
    if s.get("load1") is not None and s.get("ncpu") and s["load1"] / s["ncpu"] >= th.load_per_cpu_max:
        out.append(("warning", "load", f"load {s['load1']:.1f} on {s['ncpu']} CPUs"))
    if s.get("cpu_temp") is not None and s["cpu_temp"] >= th.cpu_temp_max_c:
        out.append(("warning", "cpu_temp", f"CPU temperature {s['cpu_temp']:.0f}°C"))
    for disk, t in sorted((s.get("disk_temps") or {}).items()):
        if t >= th.disk_temp_max_c:
            out.append(("warning", f"disk_temp:{disk}", f"disk {disk} temperature {t:.0f}°C"))
    if s.get("time_synced") is False:
        out.append(("warning", "clock", "system clock not synchronised (NTP)"))
    elif s.get("clock_offset") is not None and abs(s["clock_offset"]) >= th.clock_max_offset_ms / 1000:
        out.append(("warning", "clock", f"clock offset {s['clock_offset'] * 1000:.0f} ms"))
    return out


def describe(s):
    if not s["reachable"]:
        return s.get("error", "unreachable")

    def f(v, fmt):
        return "n/a" if v is None else fmt.format(v)
    disks = ", ".join(f"{d['mount']} {d['used_pct']:.0f}%" for d in s["disks"]) or "n/a"
    return (f"CPU {f(s.get('cpu_pct'), '{:.0f}%')} · iowait {f(s.get('iowait_pct'), '{:.0f}%')} · "
            f"load {f(s.get('load1'), '{:.1f}')} · mem {f(s.get('mem_pct'), '{:.0f}%')} · "
            f"swap {f(s.get('swap_pct'), '{:.0f}%')} · I/O busy {f(s.get('disk_util_pct'), '{:.0f}%')} · "
            f"disks {disks}"
            + (f" · CPU {s['cpu_temp']:.0f}°C" if s.get("cpu_temp") is not None else "")
            + "".join(f" · {d} {t:.0f}°C" for d, t in sorted((s.get("disk_temps") or {}).items())))
