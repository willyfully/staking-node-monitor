"""Time zone used for the daily report time and every date shown (UTC by default)."""

import os
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

_TZ = timezone.utc


def local_zone():
    """The server's time zone, following daylight saving time when its name is known."""
    name = None
    try:
        with open("/etc/timezone", encoding="utf-8") as f:
            name = f.read().strip() or None
    except OSError:
        pass
    if not name and os.path.islink("/etc/localtime"):
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
    if name and ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo  # fixed offset: last resort


def resolve(name):
    name = (name or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    if name.lower() == "local":
        return local_zone()
    if ZoneInfo is None:
        raise ValueError("named time zones need Python 3.9 or later; use UTC or local")
    return ZoneInfo(name)


def set_timezone(name):
    global _TZ
    _TZ = resolve(name)


def tz():
    return _TZ


def fmt(ts, pattern="%Y-%m-%d %H:%M %Z"):
    return datetime.fromtimestamp(ts, _TZ).strftime(pattern)


def parse(text, pattern="%Y-%m-%d %H:%M"):
    """Local wall-clock text in the configured zone -> timestamp."""
    return int(datetime.strptime(text, pattern).replace(tzinfo=_TZ).timestamp())
