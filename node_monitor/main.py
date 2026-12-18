"""Main loop and command line entry point."""

import argparse
import re
import logging
import sys
import time
from datetime import datetime, timedelta

import requests

from . import __version__
from .apis import ApiError, BeaconClient, ExecutionClient
from .checks import SlotClock, check_consensus, check_execution, describe_cc, describe_ec
from .config import load_config
from . import hosts as hostmon
from .incidents import IncidentTracker
from .notify import Notifier
from .report import build_report, configuration_text
from .store import Store
from .incidents import fmt_duration
from .rollup import rollup
from . import timeutil
from .validators import (SLASHED, attesting_by_group, proposals_from_headers, check_liveness, check_proposals, check_rewards, refresh_validators,
                         sync_assignments, upcoming_proposals)

log = logging.getLogger("node_monitor")

VALIDATOR_REFRESH_SECONDS = 6 * 3600
EPOCH_CHECK_FROM_SLOT = 16  # check epoch N-1 once half of epoch N has passed


DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}")


def summarize_inventory(inv):
    """One line: OS, kernel, CPUs, memory, hardware."""
    parts = [inv.get("os"), f"kernel {inv['kernel']}" if inv.get("kernel") else None,
             f"{inv['cpus']} CPUs" if inv.get("cpus") else None, inv.get("memory"), inv.get("hardware")]
    return " · ".join(p for p in parts if p) or "no details"


class LogNotifier:
    def send(self, level, title, text, html=None, is_report=False, attachments=None):
        log.info("[%s] %s\n%s", level, title, text)


class Monitor:
    def __init__(self, cfg, store=None, notifier=None):
        self.cfg = cfg
        self.th = cfg.thresholds
        timeutil.set_timezone(cfg.timezone)
        self.store = store or Store(cfg.database)
        self.notifier = notifier or Notifier(cfg)
        self.close_orphan_incidents()
        self.tracker = IncidentTracker(self.store, self.notifier, self.th.reminder_hours)
        self.beacons = {c.name: BeaconClient(c.beacon_url, cfg.request_timeout) for c in cfg.clients}
        self.ecs = {c.name: ExecutionClient(c.execution_url, cfg.request_timeout) for c in cfg.clients}
        self.clock = None
        self._keys_loaded = False
        self.sync_period = 256
        self.last = {}  # latest check results per client: {"cc": ..., "ec": ...}
        self.host_last = {}
        self.host_prev = {}
        self.host_keys = {}
        self.last_disk_save = 0

    def close_orphan_incidents(self):
        """Close open incidents about clients, hosts or groups no longer in the config
        (renamed or removed): nothing would ever resolve them otherwise."""
        names = {"client": {c.name for c in self.cfg.clients}, "host": {h.name for h in self.cfg.hosts},
                 "validators": {g.name for g in self.cfg.groups}, "discovery": {g.name for g in self.cfg.groups}}
        now = int(time.time())
        for inc in self.store.open_incidents():
            kind, _, rest = inc["key"].partition(":")
            retired = inc["key"].endswith(":down")  # alert type removed in a later version
            if retired or (kind in names and rest.split(":")[0] not in names[kind]):
                self.store.update_incident(inc["id"], closed=now)
                log.info("Closed incident for removed or renamed %s: %s", kind, inc["title"])

    def link(self, kind, value):
        """Explorer link (kind: validator or slot), or '' when no explorer is configured."""
        return f"{self.cfg.explorer_url}/{kind}/{value}" if self.cfg.explorer_url else ""

    # ---------- chain clock ----------
    def ensure_clock(self):
        if self.clock:
            return True
        for c in self.cfg.clients:
            try:
                b = self.beacons[c.name]
                spec = b.spec()
                self.clock = SlotClock(b.genesis_time(), int(spec["SECONDS_PER_SLOT"]),
                                       int(spec["SLOTS_PER_EPOCH"]))
                self.sync_period = int(spec.get("EPOCHS_PER_SYNC_COMMITTEE_PERIOD", 256))
                return True
            except (ApiError, KeyError, ValueError) as e:
                log.warning("Cannot read genesis/spec from %s: %s", c.name, e)
        return False

    def chain_pair(self):
        """Client pair used for chain data: first healthy one, else first reachable one."""
        for want_ok in (True, False):
            for c in self.cfg.clients:
                cc = self.last.get(c.name, {}).get("cc")
                if cc and cc["reachable"] and (cc["ok"] or not want_ok):
                    return c.name
        return None

    def chain_beacon(self):
        name = self.chain_pair()
        return self.beacons[name] if name else None

    def chain_ec(self):
        """Execution client for chain data: the healthy one of the chain pair, else any healthy one."""
        name = self.chain_pair()
        names = ([name] if name else []) + [c.name for c in self.cfg.clients if c.name != name]
        for n in names:
            ec = self.last.get(n, {}).get("ec")
            if ec and ec["ok"]:
                return self.ecs[n]
        return None

    def when(self, slot, now):
        t = self.clock.slot_time(slot)
        return (timeutil.fmt(t)
                + f" (in {fmt_duration(max(0, t - now))})")

    # ---------- status text ----------
    def status_lines(self):
        lines = []
        for c in self.cfg.clients:
            res = self.last.get(c.name, {})
            for kind, desc in (("ec", describe_ec), ("cc", describe_cc)):
                s = res.get(kind)
                if s is None:
                    continue
                label = "Execution" if kind == "ec" else "Consensus"
                mark = "OK  " if s["ok"] else "FAIL"
                lines.append(f"  [{mark}] {c.name} ({c.role}) {label}: {desc(s)}")
        for h in self.cfg.hosts:
            s = self.host_last.get(h.name)
            if s is not None:
                mark = "OK  " if not hostmon.problems(s, self.th) else "WARN"
                lines.append(f"  [{mark}] host {h.name}: {hostmon.describe(s)}")
        return lines

    def client_details(self, client, kind, s):
        label = "execution" if kind == "ec" else "consensus"
        lines = [f"{client.name} ({client.role}) {label} client",
                 f"URL: {client.execution_url if kind == 'ec' else client.beacon_url}",
                 "Problems:"] + [f"  - {p}" for p in s["problems"]]
        lines += ["", "Current state:"] + self.status_lines()
        return "\n".join(lines)

    # ---------- checks ----------
    def check_clients(self, now):
        for c in self.cfg.clients:
            cc = check_consensus(self.beacons[c.name], self.clock, self.th)
            ec = check_execution(self.ecs[c.name], self.th)
            self.last[c.name] = {"cc": cc, "ec": ec}
            self.store.add_sample(now, c.name, "cc", cc)
            self.store.add_sample(now, c.name, "ec", ec)
            for kind, smp in (("cc", cc), ("ec", ec)):
                self.track_version(c, kind, smp.get("version"), now)

        for c in self.cfg.clients:
            for kind in ("cc", "ec"):
                s = self.last[c.name][kind]
                label = "consensus" if kind == "cc" else "execution"
                first = s["problems"][0] if s["problems"] else ""
                self.tracker.observe(
                    f"client:{c.name}:{kind}", not s["ok"], severity="warning",
                    title=f"{c.name} ({c.role}) {label} client: {first}",
                    details=self.client_details(c, kind, s),
                    fail_threshold=self.th.fail_checks_before_alert, now=now)

        for kind, label in (("cc", "consensus"), ("ec", "execution")):
            all_down = all(not self.last[c.name][kind]["ok"] for c in self.cfg.clients)
            self.tracker.observe(
                f"all:{kind}", all_down, severity="critical",
                title=f"No healthy {label} client (primary and fallback down)",
                details="\n".join(["Current state:"] + self.status_lines()),
                fail_threshold=self.th.fail_checks_before_alert, now=now)

    def check_hosts(self, now):
        save_disks = now - self.last_disk_save >= 3600  # disk usage and health: one snapshot per hour
        if save_disks:
            self.last_disk_save = now
        for h in self.cfg.hosts:
            try:
                metrics = hostmon.fetch(h.node_exporter_url, self.cfg.request_timeout)
                s, counters = hostmon.snapshot(metrics, self.host_prev.get(h.name), now)
                self.host_prev[h.name] = counters
                if h.container_of:
                    hostmon.strip_host_hardware(s)
            except hostmon.ApiError as e:
                s = {"reachable": False, "error": f"node_exporter unreachable: {e}", "disks": []}
                self.host_prev.pop(h.name, None)
            self.host_last[h.name] = s
            self.store.add_host_sample(now, h.name, s, save_disks)
            if s["reachable"]:
                self.track_inventory(h.name, s.get("inventory") or {}, now)
                self.track_drives(h.name, s.get("drives") or {}, now, save_disks)

            boot = s.get("boot_time")
            if boot:
                known = self.store.get(f"boot:{h.name}")
                if known and abs(boot - known) > 60:
                    self.tracker.event("info", f"host {h.name} rebooted",
                                       f"Host {h.name} was restarted (boot time changed).",
                                       key=f"host:{h.name}:reboot", now=now)
                    self.store.add_journal(int(boot), "reboot", "machine restarted", host=h.name)
                self.store.set(f"boot:{h.name}", boot)

        for h in self.cfg.hosts:
            s = self.host_last[h.name]
            active = {f"host:{h.name}:{key}": (sev, msg) for sev, key, msg in hostmon.problems(s, self.th)}
            known = self.host_keys.setdefault(h.name, set())
            known |= set(active) | {k for k in self.tracker.open if k.startswith(f"host:{h.name}:")}
            for key in sorted(known):
                sev, msg = active.get(key, ("warning", ""))
                threshold = (self.th.fail_checks_before_alert if key.endswith(":exporter")
                             else self.th.host_checks_before_alert)
                check = key.split(":")[2]  # host:<name>:<check>[:<disk>]
                self.tracker.observe(
                    key, key in active, severity=sev, title=f"host {h.name}: {msg}",
                    details="\n".join([f"Host {h.name}: {msg}", "", "Current state:"] + self.status_lines()),
                    fail_threshold=threshold, now=now, notify=check not in self.cfg.report_only_alerts)

    def track_version(self, client, kind, version, now):
        if not version:
            return
        key = f"version:{client.name}:{kind}"
        known = self.store.get(key)
        self.store.set(key, version)
        label = "consensus" if kind == "cc" else "execution"
        if known is None:
            self.store.add_journal(now, "version", f"{label} client {version}", host=client.name)
        elif known != version:
            text = f"{label} client {known} → {version}"
            self.store.add_journal(now, "version", text, host=client.name)
            self.notifier.send("info", f"{client.name} ({client.role}) {label} client updated", text)

    def track_inventory(self, host, inv, now):
        """Journal (and announce) any change of the machine or client configuration."""
        inv = {k: DIGEST_RE.sub("", v) for k, v in inv.items()}  # an image digest alone is not a change
        key = f"inventory:{host}"
        old = self.store.get(key)
        if old is not None:
            old = {k: DIGEST_RE.sub("", v) for k, v in old.items()}
        self.store.set(key, inv)
        if old is None:
            if inv:
                self.store.add_journal(now, "inventory", "inventory recorded: " + summarize_inventory(inv),
                                       host=host)
            return
        def is_config(item):
            return item.startswith(("config ", "container "))
        if not any(is_config(i) for i in old) and any(is_config(i) for i in inv):
            # first time the collector script reports: record it in one line, not hundreds
            n = sum(1 for i in inv if is_config(i))
            self.store.add_journal(now, "config", f"client configuration recorded ({n} settings)", host=host)
            old = {**old, **{i: v for i, v in inv.items() if is_config(i)}}
        changes = []
        for item in sorted(set(old) | set(inv)):
            before, after = old.get(item), inv.get(item)
            if before == after:
                continue
            category = "config" if is_config(item) else "inventory"
            if after is None:
                text = f"{item}: removed (was {before})"
            elif before is None:
                text = f"{item}: added ({after})"
            else:
                text = f"{item}: {before} → {after}"
            changes.append((category, text))
            self.store.add_journal(now, category, text, host=host)
        if changes:
            lines = [text for _, text in changes]
            shown = lines[:20] + ([f"… and {len(lines) - 20} more"] if len(lines) > 20 else [])
            self.notifier.send("info", f"host {host}: {len(lines)} configuration change(s)",
                               "\n".join(shown))

    def track_drives(self, host, drives, now, save):
        """Store disk health hourly; journal and announce new media errors or reallocated sectors."""
        for disk, d in drives.items():
            for field, label in (("media_errors", "media errors"), ("reallocated", "reallocated sectors")):
                value = d.get(field)
                key = f"{field}:{host}:{disk}"
                known = self.store.get(key)
                if value is not None and known is not None and value > known:
                    text = f"disk {disk}: {label} {known} → {value}"
                    self.store.add_journal(now, "disk", text, host=host)
                    self.notifier.send("warning", f"host {host}: {text}",
                                       f"Host {host}, disk {disk} ({d.get('model', 'unknown model')}): "
                                       f"{label} went from {known} to {value}. Back up and plan a replacement "
                                       "if it keeps growing.")
                if value is not None:
                    self.store.set(key, value)
            if save:
                self.store.add_disk_health(now, host, disk, d)

    def refresh_validators(self, now, force=False):
        last = self.store.get("validators_refreshed", 0)
        if not force and now - last < VALIDATOR_REFRESH_SECONDS:
            return
        beacon = self.chain_beacon()
        if beacon is None:
            return
        try:
            events, errors = refresh_validators(beacon, self.store, self.cfg.groups, now)
        except ApiError as e:
            log.warning("Validator refresh failed: %s", e)
            return
        self.store.set("validators_refreshed", now)
        for err in errors:
            self.tracker.observe(f"discovery:{err.split(':')[0]}", True, severity="warning",
                                 title=f"Validator key discovery problem — {err}", details=err, now=now)
        failed = {err.split(":")[0] for err in errors}
        for g in self.cfg.groups:
            if g.name not in failed:
                self.tracker.observe(f"discovery:{g.name}", False, now=now)
        for grp, pk, idx, old, new in events:
            self.store.add_journal(now, "validator", f"validator {idx}: {old} → {new}", host=grp)
            level = "critical" if new in SLASHED else "info"
            link = self.link("validator", idx) if idx is not None else ""
            self.tracker.event(level, f"{grp}: validator {idx} status {old} → {new}",
                               f"Group: {grp}\nValidator: {idx}\nPubkey: {pk}\n"
                               f"Status: {old} → {new}\n{link}", key=f"validator:{grp}", now=now)

    def check_epochs(self, now):
        current = self.clock.epoch(now)
        if self.clock.slot_in_epoch(now) < EPOCH_CHECK_FROM_SLOT:
            return
        target = current - 1
        last = self.store.get("last_epoch_checked", -1)
        if last >= target:
            return
        self.store.set("last_epoch_checked", target)
        if last >= 0 and target - last > 1:
            self.queue_backfill(last, target, now)
        beacon = self.chain_beacon()
        if beacon is None:
            log.warning("No reachable beacon node: skipping duty checks for epoch %s", target)
            return

        try:
            check_liveness(beacon, self.store, target, now)
        except ApiError as e:  # only a fallback when attestation rewards are unavailable
            log.warning("Liveness check failed for epoch %s: %s", target, e)
        try:
            for p in check_proposals(beacon, self.store, target, now, ec=self.chain_ec()):
                grp, idx, slot = p["grp"], p["idx"], p["slot"]
                link = self.link("slot", slot)
                if p["status"] == "missed":
                    self.tracker.event("critical", f"{grp}: MISSED block proposal (validator {idx}, slot {slot})",
                                       f"Validator {idx} ({grp}) missed its proposal at slot {slot}.\n{link}\n\n"
                                       "Current state:\n" + "\n".join(self.status_lines()),
                                       key=f"proposal:{grp}", now=now)
                elif self.cfg.notify_proposals:
                    lines = [f"Validator {idx} ({grp}) proposed the block at slot {slot}."]
                    total = (p["cl_gwei"] or 0) + (p["el_gwei"] or 0)
                    title = f"{grp}: block proposed (validator {idx}, slot {slot})"
                    if p["cl_gwei"] is not None:
                        lines.append(f"Consensus reward: {p['cl_gwei'] / 1e9:.6f} ETH")
                    if p["el_gwei"] is not None:
                        lines.append(f"Execution reward: {p['el_gwei'] / 1e9:.6f} ETH ({p['el_source']}, "
                                     f"paid to {p['recipient']})")
                    if p["cl_gwei"] is not None or p["el_gwei"] is not None:
                        lines.append(f"Total: {total / 1e9:.6f} ETH")
                        title += f" — {total / 1e9:.4f} ETH"
                    self.notifier.send("info", title, "\n".join(lines + [link]))
        except ApiError as e:
            log.warning("Proposal check failed for epoch %s: %s", target, e)

        try:
            check_rewards(beacon, self.store, target - 1, now)
        except (ApiError, KeyError, ValueError) as e:
            log.warning("Attestation rewards unavailable for epoch %s: %s (using liveness)", target - 1, e)
        # Missed attestations, judged on epoch target-1 (on-chain inclusion when available).
        for g in self.cfg.groups:
            self.evaluate_attestations(g.name, target - 1, now)

    # ---------- catch-up after a stop ----------
    def queue_backfill(self, last, target, now):
        """Epochs skipped while the monitor was stopped: rewards for last..target-2 and proposals
        for last+1..target-1 (normal checks did the rest), within backfill_max_hours."""
        max_epochs = int(self.cfg.backfill_max_hours * 3600 / (self.clock.sps * self.clock.spe))
        if max_epochs <= 0:
            return
        lo = max(last, target - max_epochs)
        hi = target - 2
        if hi < lo:
            return
        q = self.store.get("backfill") or {"todo": [], "gap_from": None, "gap_to": None,
                                           "epochs": 0, "skipped": 0, "missed": {}, "lost_gwei": {},
                                           "proposed": [], "missed_blocks": [], "errors": 0}
        todo = set(q["todo"]) | set(range(lo, hi + 1))
        q["todo"] = sorted(todo)
        q["skipped"] += max(0, (target - max_epochs) - last)
        start = self.clock.slot_time((last + 1) * self.clock.spe)
        q["gap_from"] = min(q["gap_from"] or start, start)
        q["gap_to"] = now
        self.store.set("backfill", q)
        log.info("Catch-up queued for %d epoch(s) (%s to %s)", len(q["todo"]), lo, hi)

    def backfill_step(self, now):
        q = self.store.get("backfill")
        if not q:
            return
        beacon = self.chain_beacon()
        if beacon is None:
            return
        ec = self.chain_ec()
        batch, q["todo"] = q["todo"][:self.cfg.backfill_epochs_per_check], q["todo"][self.cfg.backfill_epochs_per_check:]
        for epoch in batch:
            when = self.clock.slot_time(epoch * self.clock.spe)
            try:
                for grp, missed in check_rewards(beacon, self.store, epoch, when).items():
                    for i in missed:
                        key = f"{grp}:{i}"
                        q["missed"][key] = q["missed"].get(key, 0) + 1
                row = self.store.q("SELECT grp, ideal_gwei - actual_gwei l FROM epochs WHERE epoch=?", (epoch,))
                for r in row:
                    if r["l"] is not None:
                        q["lost_gwei"][r["grp"]] = q["lost_gwei"].get(r["grp"], 0) + max(0, r["l"])
            except (ApiError, KeyError, ValueError) as e:
                log.warning("Catch-up: attestation rewards unavailable for epoch %s: %s", epoch, e)
                q["errors"] += 1
            # proposals of the following epoch (rewards lag proposals by one epoch)
            try:
                try:
                    found = check_proposals(beacon, self.store, epoch + 1, when + self.clock.spe * self.clock.sps,
                                            ec=ec)
                except ApiError:
                    found = proposals_from_headers(beacon, self.store, epoch + 1, self.clock.spe,
                                                   when + self.clock.spe * self.clock.sps, ec=ec)
                for p in found:
                    item = [p["grp"], p["idx"], p["slot"], (p["cl_gwei"] or 0) + (p["el_gwei"] or 0)]
                    (q["proposed"] if p["status"] == "proposed" else q["missed_blocks"]).append(item)
            except ApiError as e:
                log.warning("Catch-up: proposals unavailable for epoch %s: %s", epoch + 1, e)
            q["epochs"] += 1
        if q["todo"]:
            self.store.set("backfill", q)
            return
        self.store.x("DELETE FROM kv WHERE key='backfill'")
        self.send_backfill_summary(q, now)

    def send_backfill_summary(self, q, now):
        down = fmt_duration(q["gap_to"] - q["gap_from"]) if q["gap_from"] else "a while"
        missed_total = sum(q["missed"].values())
        lines = [f"The monitor was not checking the chain for about {down} "
                 f"({timeutil.fmt(q['gap_from'])} → {timeutil.fmt(q['gap_to'])}).",
                 f"Recovered from the chain: {q['epochs']} epoch(s)"
                 + (f", {q['errors']} unavailable" if q["errors"] else "")
                 + (f"; {q['skipped']} older epoch(s) beyond backfill_max_hours were not read." if q["skipped"]
                    else "."), ""]
        by_group = {}
        for key, n in q["missed"].items():
            grp, idx = key.split(":")
            by_group.setdefault(grp, {})[int(idx)] = n
        for g in self.cfg.groups:
            vals = by_group.get(g.name, {})
            lost = q["lost_gwei"].get(g.name, 0) / 1e9
            if vals:
                ordered = sorted(vals, key=lambda i: (-vals[i], i))
                lines.append(f"{g.name}: {sum(vals.values())} missed attestation(s) by {len(vals)} validator(s), "
                             f"{lost:.5f} ETH of attestation rewards missed")
                lines.append(self.validator_list(ordered, vals, limit=10))
            else:
                lines.append(f"{g.name}: no missed attestation ({lost:.5f} ETH below the maximum)")
        for grp, idx, slot, gwei in q["proposed"]:
            lines.append(f"{grp}: block proposed by validator {idx} at slot {slot}" +
                         (f", {gwei / 1e9:.4f} ETH" if gwei else ""))
        for grp, idx, slot, _ in q["missed_blocks"]:
            lines.append(f"{grp}: MISSED block proposal by validator {idx} at slot {slot}")
        level = "critical" if q["missed_blocks"] else ("warning" if missed_total else "info")
        title = (f"Catch-up after {down}: {missed_total} missed attestation(s)"
                 + (f", {len(q['proposed'])} block(s) proposed" if q["proposed"] else "")
                 + (f", {len(q['missed_blocks'])} MISSED" if q["missed_blocks"] else ""))
        self.store.add_journal(now, "catch-up", title)
        self.notifier.send(level, title, "\n".join(lines))

    def check_upcoming(self, now):
        """Announce newly assigned block proposals and sync committee duties (once per epoch)."""
        current = self.clock.epoch(now)
        if self.store.get("upcoming_checked", -1) >= current:
            return
        beacon = self.chain_beacon()
        if beacon is None:
            return
        self.store.set("upcoming_checked", current)

        notified = set(self.store.get("notified_slots", []))
        try:
            for grp, idx, slot in upcoming_proposals(beacon, self.store, (current, current + 1),
                                                     self.clock.slot(now)):
                if slot in notified:
                    continue
                notified.add(slot)
                self.notifier.send("info", f"{grp}: block proposal assigned (validator {idx}, slot {slot})",
                                   f"Validator {idx} ({grp}) will propose the block at slot {slot}, "
                                   f"{self.when(slot, now)}.\n{self.link('slot', slot)}".rstrip())
        except ApiError as e:
            log.warning("Proposer duties unavailable: %s", e)
        self.store.set("notified_slots", sorted(notified)[-200:])

        period = current // self.sync_period
        seen = set(self.store.get("notified_sync", []))
        for p in (period, period + 1):
            try:
                assigned = sync_assignments(beacon, self.store, max(current, p * self.sync_period))
            except ApiError as e:
                log.warning("Sync committee duties unavailable for period %s: %s", p, e)
                continue
            for grp, idx in assigned:
                key = f"{p}:{idx}"
                if key in seen:
                    continue
                seen.add(key)
                start, end = p * self.sync_period, (p + 1) * self.sync_period
                start_slot, end_slot = start * self.clock.spe, end * self.clock.spe
                status = "now in" if p == period else "selected for"
                self.notifier.send(
                    "info", f"{grp}: validator {idx} {status} the sync committee",
                    f"Validator {idx} ({grp}) is {status} the sync committee (period {p}).\n"
                    f"From epoch {start}, {self.when(start_slot, now)}\n"
                    f"to epoch {end}, {self.when(end_slot, now)}.\n"
                    "It must sign every slot during this time: keep the validator client and its "
                    f"beacon node online.\n{self.link('validator', idx)}".rstrip())
        self.store.set("notified_sync", sorted(seen, key=lambda k: int(k.split(":")[0]))[-200:])

    def validator_list(self, indices, counts=None, limit=25):
        items = []
        for i in indices[:limit]:
            label = self.link("validator", i) or f"validator {i}"
            items.append(f"  {label}" + (f"  ×{counts[i]}" if counts else ""))
        if len(indices) > limit:
            items.append(f"  … and {len(indices) - limit} more")
        return "\n".join(items)

    def miss_summary(self, grp, first_epoch, last_epoch):
        rows = self.store.epoch_misses(grp, first_epoch, last_epoch)
        counts = {}
        for _, _, missed in rows:
            for i in missed:
                counts[i] = counts.get(i, 0) + 1
        total = sum(counts.values())
        epochs_hit = sum(1 for _, _, m in rows if m)
        active = max((a or 0 for _, a, _ in rows), default=0)
        ordered = sorted(counts, key=lambda i: (-counts[i], i))
        lost = self.store.q("SELECT SUM(ideal_gwei - actual_gwei) l FROM epochs WHERE grp=? AND epoch>=? "
                            "AND epoch<=? AND ideal_gwei IS NOT NULL", (grp, first_epoch, last_epoch))[0]["l"]
        text = (f"Epochs {first_epoch}–{last_epoch}: {total} missed attestation(s) by "
                f"{len(counts)}/{active} validator(s), in {epochs_hit}/{len(rows)} epoch(s).")
        if lost is not None:
            text += f"\nAttestation rewards missed (penalties included): {max(0, lost) / 1e9:.5f} ETH."
        if ordered:
            text += "\nMissed attestations per validator:\n" + self.validator_list(ordered, counts)
        return text, total

    def offline_set(self, rows_by_epoch, epoch):
        """Validators that missed their attestation in each of the K epochs ending at `epoch`
        (K = missed_epochs_before_alert). None when an epoch of that run has no data."""
        k = max(1, self.th.missed_epochs_before_alert)
        sets = [rows_by_epoch.get(e) for e in range(epoch - k + 1, epoch + 1)]
        if any(x is None for x in sets):
            return None
        return set.intersection(*[set(x[1]) for x in sets])

    def evaluate_attestations(self, grp, epoch, now):
        """A validator is offline once it has missed K attestations in a row (default 2): an
        isolated miss is normal and only shows in the daily report. The alert opens when a
        validator goes offline; while it lasts, a message is sent for each epoch where more
        validators go offline; it is resolved once every validator has attested for
        `clean_epochs_to_resolve` epochs in a row."""
        key = f"validators:{grp}:attestations"
        k = max(1, self.th.missed_epochs_before_alert)
        rows = self.store.epoch_misses(grp, epoch - k, epoch)
        by_epoch = {e: (active, missed) for e, active, missed in rows}
        if epoch not in by_epoch:
            return  # no data for this epoch
        offline = self.offline_set(by_epoch, epoch)
        if offline is None:
            return  # not enough consecutive epochs of data yet
        prev = self.offline_set(by_epoch, epoch - 1) or set()
        active = by_epoch[epoch][0] or len(attesting_by_group(self.store).get(grp, []))

        inc = self.tracker.open.get(key)
        first = self.clock.epoch(inc["opened"]) - k if inc else epoch - k + 1
        summary, total = self.miss_summary(grp, first, epoch)
        state = "\n\nCurrent state:\n" + "\n".join(self.status_lines())
        head = (f"Epoch {epoch}: {len(offline)}/{active} validators offline "
                f"({k} missed attestations in a row), {active - len(offline)}/{active} online.")
        offline_list = f"\nOffline:\n{self.validator_list(sorted(offline))}" if offline else ""
        self.tracker.observe(
            key, bool(offline), severity="warning",
            title=f"{grp}: {len(offline)}/{active} validator(s) offline (epoch {epoch})",
            details=f"{head}{offline_list}\n\n{summary}{state}",
            fail_threshold=1, ok_threshold=max(1, self.th.clean_epochs_to_resolve), now=now)

        new = sorted(offline - prev)
        if inc and new:
            back = sorted(prev - offline)
            lines = [head, "", f"Newly offline ({len(new)}):", self.validator_list(new)]
            if back:
                lines += [f"Back online ({len(back)}):", self.validator_list(back)]
            lines += ["", f"Since the alert started: {total} missed attestation(s)."]
            self.notifier.send("warning", f"{grp}: {len(new)} more validator(s) offline — "
                               f"{len(offline)}/{active} offline (epoch {epoch})",
                               "\n".join(lines) + state)

    # ---------- report ----------
    def next_report_time(self, now):
        hh, mm = map(int, self.cfg.daily_report_time.split(":"))
        today = datetime.fromtimestamp(now, timeutil.tz()).replace(hour=hh, minute=mm, second=0,
                                                                    microsecond=0)
        return today if today.timestamp() > now else today + timedelta(days=1)

    def maybe_report(self, now):
        due = self.store.get("next_report")
        if due is None or self.store.get("report_time") != self.cfg.daily_report_time:
            # first run, or daily_report_time changed in the config: reschedule
            due = int(self.next_report_time(now).timestamp())
            self.store.set("next_report", due)
            self.store.set("report_time", self.cfg.daily_report_time)
        if now >= due:
            self.send_report(now)
            self.store.set("next_report", int(self.next_report_time(now + 60).timestamp()))
            self.store.prune(self.th.retention_days)
            self.daily_backup(now)

    def daily_backup(self, now):
        if not self.cfg.backup_dir:
            return
        try:
            path = self.store.backup(self.cfg.backup_dir, self.cfg.backup_keep, now)
            log.info("Database backed up to %s", path)
            self.tracker.observe("backup", False, now=now)
        except Exception as e:  # a failed backup must never stop monitoring
            log.error("Backup failed: %s", e)
            self.tracker.observe("backup", True, severity="warning", title=f"Database backup failed: {e}",
                                 details=f"Backing up the database to {self.cfg.backup_dir} failed:\n{e}",
                                 now=now)

    def send_report(self, now=None):
        text, html = build_report(self.store, self.cfg, now)
        date = timeutil.fmt(now or time.time(), "%Y-%m-%d")
        attachments = []
        if self.cfg.attach_configuration:
            attachments.append((f"configuration-{date}.txt", configuration_text(self.store, self.cfg, now)))
        self.notifier.send("report", f"Daily node report {date}", text, html, is_report=True,
                           attachments=attachments)

    # ---------- loop ----------
    def heartbeat(self):
        if self.cfg.heartbeat_url:
            try:
                requests.get(self.cfg.heartbeat_url, timeout=10)
            except requests.RequestException as e:
                log.warning("Heartbeat failed: %s", e)

    def tick(self, now=None):
        now = now or int(time.time())
        self.ensure_clock()
        self.check_hosts(now)
        self.check_clients(now)
        if self.clock and self.cfg.groups:
            # at start-up always re-read the keys, so configuration changes apply at once
            self.refresh_validators(now, force=not self._keys_loaded)
            self._keys_loaded = self._keys_loaded or self.store.get("validators_refreshed", 0) >= now
            self.check_epochs(now)
            self.backfill_step(now)
            if self.cfg.notify_duties:
                self.check_upcoming(now)
        try:
            rollup(self.store, now)
        except Exception:
            log.exception("Hourly aggregation failed")
        self.maybe_report(now)
        self.heartbeat()

    def run(self):
        self.tick()
        active = sum(1 for v in self.store.validators() if v["status"] and v["status"].startswith("active"))
        self.notifier.send("info", f"Node monitor {__version__} started",
                           f"Watching {len(self.cfg.clients)} client pair(s), {len(self.cfg.hosts)} host(s), "
                           f"{len(self.cfg.groups)} "
                           f"validator group(s), {active} active validator(s).\n\n"
                           + "\n".join(["Clients:"] + self.status_lines()))
        while True:
            interval = self.cfg.check_interval
            time.sleep(interval - (time.time() % interval))
            try:
                self.tick()
            except Exception:  # keep monitoring whatever happens
                log.exception("Unexpected error during check")


def check_config(path):
    """List options of config.example.ini missing from the user's config (their defaults
    apply) and options of the user's config that are no longer used."""
    import configparser
    import os
    example = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.example.ini")
    ref = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    ref.read(example)
    mine = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None, strict=False)
    with open(path, encoding="utf-8") as f:
        from .config import _indent_list_items
        mine.read_string(_indent_list_items(f.read()))
    fixed = ("general", "thresholds", "email", "discord")
    legacy = {("email", "use_starttls")}
    missing, obsolete = [], []
    for sec in fixed:
        if not ref.has_section(sec):
            continue
        for opt in ref[sec]:
            if not mine.has_option(sec, opt):
                missing.append(f"  [{sec}] {opt} = {ref[sec][opt]}")
        if mine.has_section(sec):
            for opt in mine[sec]:
                if not ref.has_option(sec, opt) and (sec, opt) not in legacy:
                    obsolete.append(f"  [{sec}] {opt}")
    print("New options (not in your config; the default shown is used):")
    print("\n".join(missing) or "  none")
    print("Obsolete options (ignored, you can delete them):")
    print("\n".join(obsolete) or "  none")
    print("See config.example.ini for the explanation of each option.")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="Staking node monitor")
    p.add_argument("-c", "--config", default="config.ini")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true", help="run one check, print status and exit")
    g.add_argument("--report-now", action="store_true", help="send the daily report now and exit")
    g.add_argument("--test-notify", action="store_true", help="send a test message and exit")
    g.add_argument("--check-config", action="store_true",
                   help="compare config.ini with config.example.ini: new and obsolete options")
    g.add_argument("--backup", metavar="FOLDER", nargs="?", const="",
                   help="back up the database now (to FOLDER, default: backup_dir) and exit")
    g.add_argument("--note", metavar="TEXT", help="add a manual note to the journal (see --host, --at)")
    g.add_argument("--journal", metavar="DAYS", type=int, help="print the journal of the last DAYS days")
    p.add_argument("--host", help="with --note: machine, client or validator group concerned")
    p.add_argument("--at", help="with --note: when it happened, 'YYYY-MM-DD HH:MM' UTC (default: now)")
    g.add_argument("--notify-stop", action="store_true", help="send a 'monitor stopped' message")
    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")

    if args.check_config:
        return check_config(args.config)
    cfg = load_config(args.config)
    if args.backup is not None:
        folder = args.backup or cfg.backup_dir
        if not folder:
            print("No folder: give one (--backup /path) or set backup_dir in [general].")
            return 1
        print("Backed up to", Store(cfg.database).backup(folder, cfg.backup_keep))
        return 0
    if args.note or args.journal is not None:
        store = Store(cfg.database)
        if args.note:
            ts = int(time.time())
            if args.at:
                ts = timeutil.parse(args.at)
            store.add_journal(ts, "note", args.note, host=args.host, source="manual")
            print("Note added.")
            return 0
        for row in store.journal(int(time.time()) - args.journal * 86400):
            when = timeutil.fmt(row["ts"])
            print(f"{when} [{row['category']}] {row['host'] or '-'}: {row['text']}")
        return 0
    if args.test_notify:
        Notifier(cfg).send("info", "Node monitor test message", "If you can read this, notifications work.")
        return 0
    if args.notify_stop:
        Notifier(cfg).send("warning", "Node monitor stopped",
                           "The monitoring service has stopped. No alerts will be sent until it restarts.")
        return 0

    if args.once:
        # Dry run: in-memory database, notifications only logged.
        monitor = Monitor(cfg, store=Store(":memory:"), notifier=LogNotifier())
        monitor.ensure_clock()
        monitor.check_hosts(int(time.time()) - 5)
        time.sleep(5)  # CPU and disk rates need two samples
        monitor.check_hosts(int(time.time()))
        monitor.check_clients(int(time.time()))
        print("\n".join(monitor.status_lines()))
        if monitor.clock and cfg.groups:
            monitor.refresh_validators(int(time.time()), force=True)
            for v in monitor.store.validators():
                print(f"  {v['grp']}: {v['idx']} {v['status']}")
        return 0
    monitor = Monitor(cfg)
    if args.report_now:
        monitor.send_report()
        return 0
    monitor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
