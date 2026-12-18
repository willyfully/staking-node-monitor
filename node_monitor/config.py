"""Configuration loading (INI file)."""

import configparser
import os
import re
from dataclasses import dataclass, field


@dataclass
class ClientPair:
    name: str
    role: str  # "primary" or "fallback" (informational, used in messages)
    beacon_url: str
    execution_url: str


@dataclass
class ValidatorGroup:
    name: str
    keys_dir: str = ""
    keys_command: str = ""
    keys_file: str = ""
    keys: str = ""
    indices: str = ""


@dataclass
class Host:
    name: str
    node_exporter_url: str
    container_of: str = ""  # LXC container: temperatures and drives are the host's, not monitored here


@dataclass
class Thresholds:
    fail_checks_before_alert: int = 2
    cc_max_head_lag_slots: int = 3
    cc_min_peers: int = 20
    ec_max_head_age_seconds: int = 60
    ec_min_peers: int = 10
    missed_epochs_before_alert: int = 1
    clean_epochs_to_resolve: int = 1
    reminder_hours: float = 6.0
    retention_days: int = 90  # raw per-minute samples; hourly aggregates and events are kept forever
    host_checks_before_alert: int = 5
    disk_warning_pct: float = 85.0
    disk_critical_pct: float = 95.0
    mem_max_pct: float = 90.0
    swap_max_pct: float = 50.0
    iowait_max_pct: float = 30.0
    disk_util_max_pct: float = 90.0
    load_per_cpu_max: float = 2.0
    clock_max_offset_ms: float = 100.0
    cpu_temp_max_c: float = 85.0
    disk_temp_max_c: float = 70.0
    disk_wear_warning_pct: float = 80.0
    attestation_rate_min_pct: float = 99.0  # report only: highlighted below this


@dataclass
class EmailConfig:
    enabled: bool = False
    smtp_server: str = ""
    smtp_port: int = 587
    security: str = "starttls"  # starttls (port 587), ssl (port 465) or none
    username: str = ""
    password: str = ""
    sender: str = ""
    recipients: list = field(default_factory=list)
    levels: set = field(default_factory=lambda: {"warning", "critical", "info"})
    daily_report: bool = True


@dataclass
class DiscordConfig:
    enabled: bool = False
    webhook_url: str = ""
    critical_mention: str = ""
    levels: set = field(default_factory=lambda: {"warning", "critical", "info"})
    daily_report: bool = True


@dataclass
class Config:
    check_interval: int = 60
    daily_report_time: str = "07:00"
    timezone: str = "UTC"
    report_only_alerts: set = field(default_factory=set)
    database: str = "monitor.db"
    heartbeat_url: str = ""
    backup_dir: str = ""
    backup_keep: int = 14
    explorer_url: str = "https://beaconcha.in"
    request_timeout: int = 10
    notify_proposals: bool = True
    notify_duties: bool = True
    attach_configuration: bool = True
    backfill_max_hours: float = 24.0
    backfill_epochs_per_check: int = 10
    thresholds: Thresholds = field(default_factory=Thresholds)
    email: EmailConfig = field(default_factory=EmailConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    clients: list = field(default_factory=list)
    groups: list = field(default_factory=list)
    hosts: list = field(default_factory=list)


def _security(section):
    value = section.get("security", "").strip().lower()
    if not value:  # older configs: use_starttls; port 465 always means implicit TLS
        if section.getint("smtp_port", 587) == 465:
            value = "ssl"
        else:
            value = "starttls" if section.getboolean("use_starttls", True) else "none"
    if value not in ("starttls", "ssl", "none"):
        raise ValueError("[email] security must be starttls, ssl or none")
    return value


def _levels(value):
    return {v.strip().lower() for v in value.split(",") if v.strip()}


# A line holding only public keys / validator indices, separated by commas or spaces.
_ITEM = r"(?:(?:0x)?[0-9a-fA-F]{96}|\d+)"
LIST_ITEM_RE = re.compile(rf"^\s*{_ITEM}(?:\s*[,\s]\s*{_ITEM})*\s*,?\s*(?:[;#].*)?$")


def _indent_list_items(text):
    """Let `keys =` / `indices =` hold one item per line without indentation:
    INI needs continuation lines to be indented, so indent bare items."""
    return "\n".join("    " + line.strip() if LIST_ITEM_RE.match(line) else line
                     for line in text.splitlines())


def load_config(path):
    parser = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Configuration file not found: {path}")
    with open(path, encoding="utf-8") as f:
        parser.read_string(_indent_list_items(f.read()), source=path)

    cfg = Config()
    if parser.has_section("general"):
        g = parser["general"]
        cfg.check_interval = g.getint("check_interval", cfg.check_interval)
        cfg.daily_report_time = g.get("daily_report_time", cfg.daily_report_time).strip('"')
        cfg.timezone = g.get("timezone", cfg.timezone).strip()
        cfg.report_only_alerts = _levels(g.get("report_only_alerts", ""))
        cfg.database = g.get("database", cfg.database)
        cfg.heartbeat_url = g.get("heartbeat_url", "").strip()
        cfg.backup_dir = g.get("backup_dir", "").strip()
        cfg.backup_keep = g.getint("backup_keep", cfg.backup_keep)
        cfg.explorer_url = g.get("explorer_url", cfg.explorer_url).strip().rstrip("/")
        cfg.request_timeout = g.getint("request_timeout", cfg.request_timeout)
        cfg.notify_proposals = g.getboolean("notify_proposals", cfg.notify_proposals)
        cfg.notify_duties = g.getboolean("notify_duties", cfg.notify_duties)
        cfg.attach_configuration = g.getboolean("attach_configuration", cfg.attach_configuration)
        cfg.backfill_max_hours = g.getfloat("backfill_max_hours", cfg.backfill_max_hours)
        cfg.backfill_epochs_per_check = g.getint("backfill_epochs_per_check", cfg.backfill_epochs_per_check)

    if parser.has_section("thresholds"):
        t = parser["thresholds"]
        th = cfg.thresholds
        for name, default in vars(Thresholds()).items():
            if name in t:
                th.__setattr__(name, type(default)(t.get(name)))

    if parser.has_section("email"):
        e = parser["email"]
        cfg.email = EmailConfig(
            enabled=e.getboolean("enabled", False),
            smtp_server=e.get("smtp_server", ""),
            smtp_port=e.getint("smtp_port", 587),
            security=_security(e),
            username=e.get("username", ""),
            password=e.get("password", ""),
            sender=e.get("from", e.get("username", "")),
            recipients=[r.strip() for r in e.get("to", "").split(",") if r.strip()],
            levels=_levels(e.get("levels", "info,warning,critical")),
            daily_report=e.getboolean("daily_report", True),
        )

    if parser.has_section("discord"):
        d = parser["discord"]
        cfg.discord = DiscordConfig(
            enabled=d.getboolean("enabled", False),
            webhook_url=d.get("webhook_url", "").strip(),
            critical_mention=d.get("critical_mention", "").strip(),
            levels=_levels(d.get("levels", "info,warning,critical")),
            daily_report=d.getboolean("daily_report", True),
        )

    for section in parser.sections():
        if section.startswith("client:"):
            s = parser[section]
            cfg.clients.append(ClientPair(
                name=section.split(":", 1)[1].strip(),
                role=s.get("role", "primary"),
                beacon_url=s.get("beacon_url", "").rstrip("/"),
                execution_url=s.get("execution_url", "").rstrip("/"),
            ))
        elif section.startswith("host:"):
            cfg.hosts.append(Host(name=section.split(":", 1)[1].strip(),
                                  node_exporter_url=parser[section].get("node_exporter_url", "").strip(),
                                  container_of=parser[section].get("container_of", "").strip()))
        elif section.startswith("validators:"):
            s = parser[section]
            cfg.groups.append(ValidatorGroup(
                name=section.split(":", 1)[1].strip(),
                keys_dir=s.get("keys_dir", "").strip(),
                keys_command=s.get("keys_command", "").strip(),
                keys_file=s.get("keys_file", "").strip(),
                keys=s.get("keys", "").strip(),
                indices=s.get("indices", "").strip(),
            ))

    if not cfg.clients:
        raise ValueError("At least one [client:NAME] section is required")
    # Primary clients first: they are queried first for chain data.
    cfg.clients.sort(key=lambda c: 0 if c.role == "primary" else 1)
    return cfg
