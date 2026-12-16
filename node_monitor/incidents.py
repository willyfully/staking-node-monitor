"""Turns raw check results into incidents with debounce, escalation and reminders."""

import time


def fmt_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


class IncidentTracker:
    def __init__(self, store, notifier, reminder_hours):
        self.store = store
        self.notifier = notifier
        self.reminder_seconds = reminder_hours * 3600
        self.fail_counts = {}
        self.ok_counts = {}
        # Reload open incidents so a restart neither re-alerts nor forgets them.
        self.open = {row["key"]: dict(row) for row in store.open_incidents()}

    def observe(self, key, failing, *, severity="warning", title="", details="",
                fail_threshold=1, ok_threshold=1, now=None, notify=True):
        """Feed one observation. Opens/updates/closes the incident for `key`.
        notify=False records the incident (report, statistics) without sending messages."""
        now = now or int(time.time())
        if failing:
            self.ok_counts[key] = 0
            self.fail_counts[key] = self.fail_counts.get(key, 0) + 1
            inc = self.open.get(key)
            if inc is None:
                if self.fail_counts[key] >= fail_threshold:
                    inc_id = self.store.open_incident(key, severity, title, details, now)
                    self.open[key] = {"id": inc_id, "key": key, "severity": severity, "title": title,
                                      "opened": now, "last_notified": now, "details": details}
                    if notify:
                        self.notifier.send(severity, title, details)
                return
            escalated = severity == "critical" and inc["severity"] != "critical"
            reminder_due = (severity == "critical" and self.reminder_seconds > 0
                            and now - inc["last_notified"] >= self.reminder_seconds)
            if (escalated or reminder_due) and notify:
                prefix = "ESCALATED: " if escalated else \
                    f"STILL FAILING ({fmt_duration(now - inc['opened'])}): "
                self.notifier.send(severity, prefix + title, details)
                inc.update(severity=severity, last_notified=now)
                self.store.update_incident(inc["id"], severity=severity, last_notified=now)
            inc["details"] = details
        else:
            self.fail_counts[key] = 0
            self.ok_counts[key] = self.ok_counts.get(key, 0) + 1
            inc = self.open.get(key)
            if inc is not None and self.ok_counts[key] >= ok_threshold:
                self.store.update_incident(inc["id"], closed=now, details=inc["details"])
                del self.open[key]
                duration = fmt_duration(now - inc["opened"])
                if notify:
                    self.notifier.send("resolved", f"RESOLVED: {inc['title']}",
                                       f"Resolved after {duration}.\n\n{details}".rstrip())

    def update(self, key, severity, title, details, every_seconds, now=None):
        """Send a progress message for an open incident, at most every `every_seconds`."""
        now = now or int(time.time())
        inc = self.open.get(key)
        if inc is None or now - inc["last_notified"] < every_seconds:
            return
        self.notifier.send(severity, title, details)
        inc["last_notified"] = now
        self.store.update_incident(inc["id"], last_notified=now)

    def event(self, severity, title, details, key="event", now=None):
        """One-off event (e.g. missed proposal): logged as an instantly closed incident."""
        now = now or int(time.time())
        inc_id = self.store.open_incident(key, severity, title, details, now)
        self.store.update_incident(inc_id, closed=now)
        self.notifier.send(severity, title, details)
