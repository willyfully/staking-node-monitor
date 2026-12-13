"""Validator discovery (from keystores) and per-epoch duty checks."""

import logging
import os
import re
import subprocess
import time

log = logging.getLogger("node_monitor")

PUBKEY_RE = re.compile(r"(?<![0-9a-fA-F])(?:0x)?([0-9a-fA-F]{96})(?![0-9a-fA-F])")
ATTESTING = {"active_ongoing", "active_exiting", "active_slashed"}
EXITED = {"exited_unslashed", "exited_slashed", "withdrawal_possible", "withdrawal_done"}
SLASHED = {"active_slashed", "exited_slashed"}


def status_bucket(status):
    if status in ATTESTING:
        return "active"
    if status in EXITED:
        return "exited"
    if status and status.startswith("pending"):
        return "pending"
    return "unknown"


def extract_pubkeys(text):
    return {"0x" + m.lower() for m in PUBKEY_RE.findall(text)}


def discover_pubkeys(group):
    """Collect pubkeys from keystore file/dir names and contents (EIP-2335 keystores
    carry a plaintext "pubkey"), a key list file, or the output of a command."""
    keys = set()
    if group.keys_dir:
        if not os.path.isdir(group.keys_dir):
            raise FileNotFoundError(f"keys_dir not found: {group.keys_dir}")
        for root, dirs, files in os.walk(group.keys_dir):
            for name in dirs + files:
                keys |= extract_pubkeys(name)
            for name in files:
                if name.endswith(".json"):
                    try:
                        with open(os.path.join(root, name), encoding="utf-8", errors="ignore") as f:
                            keys |= extract_pubkeys(f.read(100_000))
                    except OSError as e:
                        log.warning("Cannot read %s: %s", name, e)
    if group.keys_file:
        with open(group.keys_file, encoding="utf-8") as f:
            keys |= extract_pubkeys(f.read())
    if group.keys_command:
        out = subprocess.run(group.keys_command, shell=True, capture_output=True,
                             text=True, timeout=120)
        if out.returncode != 0:
            raise RuntimeError(f"keys_command failed ({out.returncode}): {out.stderr.strip()[:300]}")
        keys |= extract_pubkeys(out.stdout)
    return keys


def refresh_validators(beacon, store, groups, now=None):
    """Re-discover keys and refresh on-chain status. Returns (events, errors)."""
    now = now or int(time.time())
    events, errors = [], []
    known = {r["pubkey"]: dict(r) for r in store.validators()}
    for group in groups:
        try:
            pubkeys = discover_pubkeys(group)
        except Exception as e:
            errors.append(f"{group.name}: key discovery failed: {e}")
            continue
        if not pubkeys:
            errors.append(f"{group.name}: no validator keys found")
            continue
        states = {d["validator"]["pubkey"].lower(): d for d in beacon.validators(sorted(pubkeys))}
        for pk in pubkeys:
            d = states.get(pk)
            if d is None:
                status, idx, eff = "not_deposited", None, None
            else:
                status, idx = d["status"], int(d["index"])
                eff = int(d["validator"]["effective_balance"])
            old = known.get(pk)
            old_status = old["status"] if old else None
            if old_status != status:
                store.add_validator_event(now, group.name, pk, idx, old_status, status)
                if old is not None:  # don't announce the initial import
                    events.append((group.name, pk, idx, old_status, status))
            store.upsert_validator(pk, group.name, idx, status, eff, now)
    return events, errors


def attesting_by_group(store):
    out = {}
    for r in store.validators():
        if r["idx"] is not None and r["status"] in ATTESTING:
            out.setdefault(r["grp"], []).append(r)
    return out


def check_liveness(beacon, store, epoch, now=None):
    """Returns {group: (active_count, missed_indices)}."""
    now = now or int(time.time())
    result = {}
    for grp, vals in attesting_by_group(store).items():
        indices = [v["idx"] for v in vals]
        live = beacon.liveness(epoch, indices)
        missed = sorted(i for i in indices if not live.get(i, False))
        store.save_liveness(epoch, grp, now, len(indices), len(indices) - len(missed), missed)
        result[grp] = (len(indices), missed)
    return result


def check_rewards(beacon, store, epoch, now=None):
    """Attestation effectiveness: actual vs ideal head+target+source rewards."""
    now = now or int(time.time())
    for grp, vals in attesting_by_group(store).items():
        indices = [v["idx"] for v in vals]
        data = beacon.attestation_rewards(epoch, indices)
        ideal_by_eb = {int(i["effective_balance"]): i for i in data["ideal_rewards"]}
        eb_by_idx = {v["idx"]: v["effective_balance"] or 0 for v in vals}
        actual = ideal = 0
        for t in data["total_rewards"]:
            idx = int(t["validator_index"])
            actual += sum(int(t.get(k, 0)) for k in ("head", "target", "source"))
            eb = eb_by_idx.get(idx, 0)
            candidates = [b for b in ideal_by_eb if b <= eb]
            if candidates:
                ib = ideal_by_eb[max(candidates)]
                ideal += sum(int(ib.get(k, 0)) for k in ("head", "target", "source"))
        store.save_rewards(epoch, grp, now, actual, ideal)


def check_proposals(beacon, store, epoch, now=None):
    """Returns list of (group, index, slot, status) for our proposals in `epoch`."""
    now = now or int(time.time())
    ours = {r["idx"]: r["grp"] for r in store.validators() if r["idx"] is not None}
    out = []
    for duty in beacon.proposer_duties(epoch):
        idx = int(duty["validator_index"])
        if idx not in ours:
            continue
        slot = int(duty["slot"])
        header = beacon.block_header(slot)
        proposed = header is not None and int(header["header"]["message"]["proposer_index"]) == idx
        status = "proposed" if proposed else "missed"
        store.save_proposal(slot, now, ours[idx], idx, status)
        out.append((ours[idx], idx, slot, status))
    return out
