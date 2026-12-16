"""Validator discovery (from keystores) and per-epoch duty checks."""

import logging
import os
import re
import subprocess
import time

from .apis import ApiError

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


INDEX_LINE_RE = re.compile(r"^\s*(\d+)\s*(?:[#;].*)?$", re.M)


def extract_indices(text):
    """Validator indices: integers alone on a line, or in a comma/space separated list."""
    return {int(m) for m in INDEX_LINE_RE.findall(text)}


def discover(group):
    """Return (pubkeys, indices) for a group, from every configured source."""
    keys = discover_pubkeys(group)
    indices = set()
    if group.indices:
        indices |= {int(i) for i in re.split(r"[\s,]+", group.indices.strip()) if i}
    if group.keys_file:
        with open(group.keys_file, encoding="utf-8") as f:
            indices |= extract_indices(f.read())
    return keys, indices


def discover_pubkeys(group):
    """Collect pubkeys from keystore file/dir names and contents (EIP-2335 keystores
    carry a plaintext "pubkey"), a key list file, the config itself, or the output of a command."""
    keys = extract_pubkeys(group.keys) if group.keys else set()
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
            pubkeys, indices = discover(group)
        except Exception as e:
            errors.append(f"{group.name}: key discovery failed: {e}")
            continue
        if not pubkeys and not indices:
            errors.append(f"{group.name}: no validator keys found")
            continue
        found = beacon.validators(sorted(pubkeys) + [str(i) for i in sorted(indices)])
        states = {d["validator"]["pubkey"].lower(): d for d in found}
        missing = indices - {int(d["index"]) for d in found}
        if missing:
            errors.append(f"{group.name}: unknown validator index(es) {sorted(missing)}")
        pubkeys = pubkeys | set(states)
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
        # keys removed from this group's configuration are no longer followed
        for r in store.validators(group.name):
            if r["pubkey"] not in pubkeys:
                store.x("DELETE FROM validators WHERE pubkey=?", (r["pubkey"],))
                store.add_validator_event(now, group.name, r["pubkey"], r["idx"], r["status"], "removed")
    # groups removed from the configuration
    names = {g.name for g in groups}
    for r in store.validators():
        if r["grp"] not in names:
            store.x("DELETE FROM validators WHERE pubkey=?", (r["pubkey"],))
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
    """Attestation effectiveness (actual vs ideal head+target+source rewards) and on-chain
    misses: validators with no positive head, target or source reward, i.e. whose attestation
    was not included in time (what explorers such as beaconcha.in report as missed).
    Returns {group: [missed indices]}."""
    now = now or int(time.time())
    result = {}
    for grp, vals in attesting_by_group(store).items():
        indices = [v["idx"] for v in vals]
        data = beacon.attestation_rewards(epoch, indices)
        ideal_by_eb = {int(i["effective_balance"]): i for i in data["ideal_rewards"]}
        eb_by_idx = {v["idx"]: v["effective_balance"] or 0 for v in vals}
        actual = ideal = 0
        missed = []
        for t in data["total_rewards"]:
            idx = int(t["validator_index"])
            parts = [int(t.get(k, 0)) for k in ("head", "target", "source")]
            actual += sum(parts)
            if all(v <= 0 for v in parts):
                missed.append(idx)
            eb = eb_by_idx.get(idx, 0)
            candidates = [b for b in ideal_by_eb if b <= eb]
            if candidates:
                ib = ideal_by_eb[max(candidates)]
                ideal += sum(int(ib.get(k, 0)) for k in ("head", "target", "source"))
        store.save_rewards(epoch, grp, now, actual, ideal, sorted(missed), active=len(indices))
        result[grp] = sorted(missed)
    return result


def execution_reward(beacon, ec, slot):
    """Execution layer reward of our block: (gwei, source, recipient).
    MEV-boost blocks end with a payment from the builder (the payload fee recipient)
    to the proposer's fee recipient; locally built blocks earn the priority fees."""
    payload = beacon.execution_payload(slot)
    number = int(payload["block_number"])
    fee_recipient = payload["fee_recipient"].lower()
    block = ec.block_with_txs(number)
    txs = block.get("transactions") or []
    if txs and txs[-1]["from"].lower() == fee_recipient and txs[-1].get("to"):
        return int(txs[-1]["value"], 16) // 10**9, "MEV", txs[-1]["to"]
    base_fee = int(payload["base_fee_per_gas"])
    fees = sum(int(r["gasUsed"], 16) * (int(r["effectiveGasPrice"], 16) - base_fee)
               for r in ec.block_receipts(number))
    return fees // 10**9, "priority fees", fee_recipient


def check_proposals(beacon, store, epoch, now=None, ec=None):
    """Returns list of dicts for our proposals in `epoch`, with rewards when available."""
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
        p = {"grp": ours[idx], "idx": idx, "slot": slot, "status": "proposed" if proposed else "missed",
             "cl_gwei": None, "el_gwei": None, "el_source": None, "recipient": None}
        if proposed:
            try:
                p["cl_gwei"] = beacon.block_rewards(slot)
            except (ApiError, KeyError, ValueError) as e:
                log.warning("Block reward unavailable for slot %s: %s", slot, e)
            if ec is not None:
                try:
                    p["el_gwei"], p["el_source"], p["recipient"] = execution_reward(beacon, ec, slot)
                except (ApiError, KeyError, ValueError, TypeError) as e:
                    log.warning("Execution reward unavailable for slot %s: %s", slot, e)
        store.save_proposal(slot, now, p["grp"], idx, p["status"], p["cl_gwei"], p["el_gwei"], p["el_source"])
        out.append(p)
    return out


def proposals_from_headers(beacon, store, epoch, slots_per_epoch, now, ec=None):
    """Fallback for past epochs when proposer duties are not served: find our blocks by reading
    each slot's header (missed proposals cannot be told apart from other validators' then)."""
    ours = {r["idx"]: r["grp"] for r in store.validators() if r["idx"] is not None}
    out = []
    for slot in range(epoch * slots_per_epoch, (epoch + 1) * slots_per_epoch):
        header = beacon.block_header(slot)
        if header is None:
            continue
        idx = int(header["header"]["message"]["proposer_index"])
        if idx not in ours:
            continue
        p = {"grp": ours[idx], "idx": idx, "slot": slot, "status": "proposed",
             "cl_gwei": None, "el_gwei": None, "el_source": None, "recipient": None}
        try:
            p["cl_gwei"] = beacon.block_rewards(slot)
        except (ApiError, KeyError, ValueError):
            pass
        if ec is not None:
            try:
                p["el_gwei"], p["el_source"], p["recipient"] = execution_reward(beacon, ec, slot)
            except (ApiError, KeyError, ValueError, TypeError):
                pass
        store.save_proposal(slot, now, p["grp"], idx, "proposed", p["cl_gwei"], p["el_gwei"], p["el_source"])
        out.append(p)
    return out


def upcoming_proposals(beacon, store, epochs, after_slot):
    """Our proposer duties in `epochs` after `after_slot`: list of (group, index, slot)."""
    ours = {r["idx"]: r["grp"] for r in store.validators() if r["idx"] is not None}
    out = []
    for epoch in epochs:
        for duty in beacon.proposer_duties(epoch):
            idx, slot = int(duty["validator_index"]), int(duty["slot"])
            if idx in ours and slot > after_slot:
                out.append((ours[idx], idx, slot))
    return out


def sync_assignments(beacon, store, epoch):
    """Our validators in the sync committee for the period containing `epoch`."""
    groups = attesting_by_group(store)
    by_idx = {v["idx"]: grp for grp, vals in groups.items() for v in vals}
    if not by_idx:
        return []
    duties = beacon.sync_duties(epoch, sorted(by_idx))
    return [(by_idx[int(d["validator_index"])], int(d["validator_index"])) for d in duties
            if int(d["validator_index"]) in by_idx]
