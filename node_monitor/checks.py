"""Health checks for consensus (beacon) and execution clients."""

import time

from .apis import ApiError


class SlotClock:
    def __init__(self, genesis_time, seconds_per_slot=12, slots_per_epoch=32):
        self.genesis = genesis_time
        self.sps = seconds_per_slot
        self.spe = slots_per_epoch

    def slot(self, now=None):
        return int(((now or time.time()) - self.genesis) // self.sps)

    def epoch(self, now=None):
        return self.slot(now) // self.spe

    def slot_in_epoch(self, now=None):
        return self.slot(now) % self.spe

    def slot_time(self, slot):
        return self.genesis + slot * self.sps


def check_consensus(beacon, clock, th):
    s = {"ok": False, "reachable": False, "problems": [], "lag": None, "peers": None, "version": None}
    try:
        sync = beacon.syncing()
        s["reachable"] = True
        head_slot = int(sync["head_slot"])
        s["sync_distance"] = int(sync.get("sync_distance", 0))
        s["is_syncing"] = bool(sync.get("is_syncing"))
        s["is_optimistic"] = bool(sync.get("is_optimistic", False))
        s["el_offline"] = bool(sync.get("el_offline", False))
        s["head_slot"] = head_slot
        if clock:
            s["lag"] = max(0, clock.slot() - head_slot)
        else:
            s["lag"] = s["sync_distance"]
        s["peers"] = beacon.peer_count()
        try:
            s["version"] = beacon.version()
        except ApiError:
            pass
    except (ApiError, KeyError, ValueError) as e:
        s["problems"].append(f"API unreachable or invalid: {e}")
        return s

    p = s["problems"]
    if s["is_syncing"]:
        p.append(f"syncing (sync distance {s['sync_distance']})")
        lag, s["lag"] = s["lag"], None  # keep head lag statistics for a running node only
    else:
        lag = s["lag"]
    if not s["is_syncing"] and lag > th.cc_max_head_lag_slots:
        p.append(f"head is {s['lag']} slots behind (max {th.cc_max_head_lag_slots})")
    if s["is_optimistic"]:
        p.append("optimistic mode (execution client not validating)")
    if s["el_offline"]:
        p.append("execution client offline (as seen by the CC)")
    if s["peers"] < th.cc_min_peers:
        p.append(f"low peer count ({s['peers']} < {th.cc_min_peers})")
    s["ok"] = not p
    return s


def check_execution(ec, th):
    s = {"ok": False, "reachable": False, "problems": [], "lag": None, "peers": None, "version": None}
    try:
        syncing = ec.syncing()
        s["reachable"] = True
        block = ec.latest_block()
        s["block_number"] = int(block["number"], 16)
        s["lag"] = max(0.0, time.time() - int(block["timestamp"], 16))
        s["peers"] = ec.peer_count()
        try:
            s["version"] = ec.version()
        except ApiError:
            pass
    except (ApiError, KeyError, ValueError, TypeError) as e:
        s["problems"].append(f"RPC unreachable or invalid: {e}")
        return s

    p = s["problems"]
    if syncing:
        try:
            behind = int(syncing["highestBlock"], 16) - int(syncing["currentBlock"], 16)
            p.append(f"syncing ({behind} blocks behind)")
        except (KeyError, TypeError, ValueError):
            p.append("syncing")
        s["lag"] = None  # head age is meaningless while syncing (often the genesis block)
    elif s["lag"] > th.ec_max_head_age_seconds:
        p.append(f"latest block is {s['lag']:.0f}s old (max {th.ec_max_head_age_seconds}s)")
    if s["peers"] < th.ec_min_peers:
        p.append(f"low peer count ({s['peers']} < {th.ec_min_peers})")
    s["ok"] = not p
    return s


def describe_cc(s):
    if not s["reachable"]:
        return s["problems"][0]
    lag = "n/a (syncing)" if s["lag"] is None else f"{s['lag']} slots"
    return (f"head lag {lag} · sync distance {s.get('sync_distance')} · "
            f"peers {s['peers']} · optimistic {'yes' if s.get('is_optimistic') else 'no'} · "
            f"EL offline {'yes' if s.get('el_offline') else 'no'}"
            + (f" · {s['version']}" if s.get("version") else ""))


def describe_ec(s):
    if not s["reachable"]:
        return s["problems"][0]
    age = "n/a (syncing)" if s["lag"] is None else f"{s['lag']:.0f}s"
    return (f"block {s.get('block_number')} · head age {age} · peers {s['peers']}"
            + (f" · {s['version']}" if s.get("version") else ""))
