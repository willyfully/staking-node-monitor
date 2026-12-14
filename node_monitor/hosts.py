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
          "smartmon_temperature_celsius_raw_value",
          # inventory
          "node_uname_info", "node_os_info", "node_dmi_info", "node_network_speed_bytes", "node_nvme_info",
          "smartmon_device_info",
          # disk health (textfile collectors: nvme_metrics, smartmon)
          "nvme_percentage_used_ratio", "nvme_available_spare_ratio", "nvme_media_errors_total",
          "nvme_critical_warning_total", "nvme_power_on_hours_total", "nvme_data_units_written_total",
          "smartmon_device_smart_healthy", "smartmon_power_on_hours_raw_value",
          "smartmon_reallocated_sector_ct_raw_value", "smartmon_percentage_used_raw_value",
          "smartmon_media_errors_raw_value",
          # client configuration (scripts/collect_config.py)
          "staking_config_info", "staking_container_info")
CPU_CHIPS = {"coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal"}
DISK_CHIPS = {"nvme", "drivetemp"}
CPU_ZONES = {"x86_pkg_temp", "cpu-thermal", "soc-thermal"}
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "vfat"}
DISK_RE = re.compile(r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|md\d+)$")


def _unescape(value):
    return value.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")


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
        labels = {k: _unescape(v) for k, v in LABEL_RE.findall(m.group(2) or "")}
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
    s["inventory"] = inventory(metrics, s)
    s["drives"] = disk_health(metrics)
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


SECRET_LABEL_RE = re.compile(r"serial|uuid", re.I)


def _disk_name(value):
    """'/dev/nvme0', 'nvme0n1' and 'nvme0' are the same drive: name it 'nvme0'."""
    return re.sub(r"^(nvme\d+)n\d+$", r"\1", (value or "?").replace("/dev/", ""))


def inventory(metrics, sample=None):
    """Flat {item: value} description of the machine and of the clients' configuration,
    compared from one check to the next to journal what changed."""
    inv = {}
    for lbl, _ in metrics.get("node_os_info", [])[:1]:
        inv["os"] = lbl.get("pretty_name") or lbl.get("name")
    for lbl, _ in metrics.get("node_uname_info", [])[:1]:
        inv["kernel"] = lbl.get("release")
        inv["architecture"] = lbl.get("machine")
    for lbl, _ in metrics.get("node_dmi_info", [])[:1]:
        hw = " ".join(x for x in (lbl.get("system_vendor"), lbl.get("product_name")) if x)
        if hw:
            inv["hardware"] = hw
        board = " ".join(x for x in (lbl.get("board_vendor"), lbl.get("board_name")) if x)
        if board:
            inv["board"] = board
        bios = " ".join(x for x in (lbl.get("bios_version"), f"({lbl['bios_date']})" if lbl.get("bios_date")
                                    else "") if x)
        if bios:
            inv["bios"] = bios
    if sample:
        if sample.get("ncpu"):
            inv["cpus"] = str(sample["ncpu"])
        for d in sample.get("disks", []):
            inv[f"filesystem {d['mount']}"] = f"{d['size'] / 1e9:.0f} GB"
    mem = metrics.get("node_memory_MemTotal_bytes")
    if mem:
        inv["memory"] = f"{mem[0][1] / 2**30:.0f} GiB"
    for lbl, v in metrics.get("node_network_speed_bytes", []):
        dev = lbl.get("device", "")
        if v > 0 and not dev.startswith(("veth", "docker", "br-", "lo")):
            inv[f"network {dev}"] = f"{v * 8 / 1e6:.0f} Mbit/s"
    for lbl, _ in metrics.get("node_nvme_info", []):
        inv[f"drive {_disk_name(lbl.get('device'))}"] = " ".join(
            x for x in (lbl.get("model"), f"firmware {lbl['firmware_revision']}"
                        if lbl.get("firmware_revision") else "") if x)
    for lbl, _ in metrics.get("smartmon_device_info", []):
        name = f"drive {_disk_name(lbl.get('disk'))}"
        model = lbl.get("device_model") or lbl.get("model_name") or lbl.get("model_family")
        if model and name not in inv:
            fw = lbl.get("firmware_version")
            inv[name] = model + (f" firmware {fw}" if fw else "")
    for lbl, _ in metrics.get("staking_config_info", []):
        inv[f"config {lbl.get('source')}:{lbl.get('key')}"] = lbl.get("value", "")
    for lbl, _ in metrics.get("staking_container_info", []):
        inv[f"container {lbl.get('name')}"] = lbl.get("image", "")
    return {k: v for k, v in inv.items() if v and not SECRET_LABEL_RE.search(k)}


def disk_health(metrics):
    """{disk: {...}} from the nvme_metrics and smartmon textfile collectors."""
    drives = {}

    def put(metric, field, label, scale=1.0, conv=float):
        for lbl, v in metrics.get(metric, []):
            d = drives.setdefault(_disk_name(lbl.get(label)), {})
            d[field] = conv(v * scale)

    put("nvme_percentage_used_ratio", "wear_pct", "device", 100)
    put("nvme_available_spare_ratio", "spare_pct", "device", 100)
    put("nvme_media_errors_total", "media_errors", "device", conv=int)
    put("nvme_critical_warning_total", "critical_warning", "device", conv=int)
    put("nvme_power_on_hours_total", "power_on_hours", "device", conv=int)
    put("nvme_data_units_written_total", "written_tb", "device", 512000 / 1e12)
    for lbl, v in metrics.get("smartmon_device_smart_healthy", []):
        drives.setdefault(_disk_name(lbl.get("disk")), {})["healthy"] = bool(v)
    for metric, field in (("smartmon_power_on_hours_raw_value", "power_on_hours"),
                          ("smartmon_media_errors_raw_value", "media_errors"),
                          ("smartmon_reallocated_sector_ct_raw_value", "reallocated"),
                          ("smartmon_percentage_used_raw_value", "wear_pct")):
        for lbl, v in metrics.get(metric, []):
            d = drives.setdefault(_disk_name(lbl.get("disk")), {})
            d.setdefault(field, int(v) if field != "wear_pct" else float(v))
    names = {}
    for lbl, _ in metrics.get("node_nvme_info", []):
        names[_disk_name(lbl.get("device"))] = lbl.get("model")
    for lbl, _ in metrics.get("smartmon_device_info", []):
        names.setdefault(_disk_name(lbl.get("disk")), lbl.get("device_model") or lbl.get("model_name"))
    for disk, d in drives.items():
        model = names.get(disk) or names.get(re.sub(r"n\d+$", "", disk))
        if model:
            d["model"] = model
    return drives


HOST_HARDWARE = ("hardware", "board", "bios", "drive ", "network ")


def strip_host_hardware(s):
    """In a container, sensors, drives and hardware details belong to the host machine:
    drop them so they are monitored (and alerted on) once, on the host."""
    s["cpu_temp"], s["disk_temps"], s["disk_temp"], s["drives"] = None, {}, None, {}
    s["inventory"] = {k: v for k, v in (s.get("inventory") or {}).items() if not k.startswith(HOST_HARDWARE)}


def temperatures(metrics):
    """CPU temperature (hottest CPU sensor) and {disk: temperature} from hwmon,
    thermal zones and the smartmon textfile collector."""
    names = {lbl.get("chip"): lbl.get("chip_name") for lbl, _ in metrics.get("node_hwmon_chip_names", [])}
    cpu, disks = [], {}
    for lbl, v in metrics.get("node_hwmon_temp_celsius", []):
        chip = lbl.get("chip", "")
        kind = names.get(chip) or chip.split("_")[0]
        if kind not in CPU_CHIPS and chip.endswith("00:18_3"):
            kind = "k10temp"  # AMD CPU sensor, at PCI 00:18.3 when chip names are not exported
        if not 0 < v < 150:  # unplugged or bogus sensors
            continue
        if kind in CPU_CHIPS:
            cpu.append(v)
        elif kind in DISK_CHIPS:
            disk = _disk_name(re.sub(r"^(nvme_|platform_)", "", chip))
            disks[disk] = max(v, disks.get(disk, 0))
    if not cpu:
        cpu = [v for lbl, v in metrics.get("node_thermal_zone_temp", [])
               if lbl.get("type") in CPU_ZONES and 0 < v < 150]
    for lbl, v in metrics.get("smartmon_temperature_celsius_raw_value", []):
        disk = _disk_name(lbl.get("disk"))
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
    for disk, d in sorted((s.get("drives") or {}).items()):
        if d.get("healthy") is False:
            out.append(("critical", f"smart:{disk}", f"disk {disk} SMART health check FAILED"))
        if d.get("critical_warning"):
            out.append(("warning", f"nvme_warning:{disk}", f"disk {disk} reports an NVMe critical warning "
                                                            f"({d['critical_warning']})"))
        if d.get("wear_pct") is not None and d["wear_pct"] >= th.disk_wear_warning_pct:
            out.append(("warning", f"wear:{disk}", f"disk {disk} worn out at {d['wear_pct']:.0f}%"))
        if d.get("spare_pct") is not None and d["spare_pct"] < 10:
            out.append(("warning", f"spare:{disk}", f"disk {disk} spare blocks down to {d['spare_pct']:.0f}%"))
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
