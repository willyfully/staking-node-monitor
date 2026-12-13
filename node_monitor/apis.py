"""Thin clients for the standard Beacon API and execution JSON-RPC."""

import requests


class ApiError(Exception):
    pass


class BeaconClient:
    def __init__(self, url, timeout=10):
        self.url = url
        self.timeout = timeout
        self.session = requests.Session()

    def _request(self, method, path, **kwargs):
        try:
            r = self.session.request(method, self.url + path, timeout=self.timeout, **kwargs)
        except requests.RequestException as e:
            raise ApiError(f"{type(e).__name__}: {e}") from e
        return r

    def get(self, path, params=None, allow_404=False):
        r = self._request("GET", path, params=params)
        if allow_404 and r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ApiError(f"GET {path} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def post(self, path, body):
        r = self._request("POST", path, json=body)
        if r.status_code != 200:
            raise ApiError(f"POST {path} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    # --- node ---
    def syncing(self):
        return self.get("/eth/v1/node/syncing")["data"]

    def peer_count(self):
        return int(self.get("/eth/v1/node/peer_count")["data"]["connected"])

    def version(self):
        return self.get("/eth/v1/node/version")["data"]["version"]

    # --- chain ---
    def genesis_time(self):
        return int(self.get("/eth/v1/beacon/genesis")["data"]["genesis_time"])

    def spec(self):
        return self.get("/eth/v1/config/spec")["data"]

    def validators(self, ids):
        """State of the given validators (pubkeys or indices) at head."""
        ids = [str(i) for i in ids]
        if not ids:
            return []
        try:
            return self.post("/eth/v1/beacon/states/head/validators", {"ids": ids})["data"]
        except ApiError:
            # Older clients only support GET; keep URLs short.
            out = []
            for i in range(0, len(ids), 20):
                chunk = ids[i:i + 20]
                out += self.get("/eth/v1/beacon/states/head/validators",
                                params={"id": ",".join(chunk)})["data"]
            return out

    def liveness(self, epoch, indices):
        data = self.post(f"/eth/v1/validator/liveness/{epoch}", [str(i) for i in indices])["data"]
        return {int(d["index"]): bool(d["is_live"]) for d in data}

    def attestation_rewards(self, epoch, indices):
        return self.post(f"/eth/v1/beacon/rewards/attestations/{epoch}",
                         [str(i) for i in indices])["data"]

    def proposer_duties(self, epoch):
        return self.get(f"/eth/v1/validator/duties/proposer/{epoch}")["data"]

    def sync_duties(self, epoch, indices):
        return self.post(f"/eth/v1/validator/duties/sync/{epoch}", [str(i) for i in indices])["data"]

    def block_rewards(self, slot):
        """Consensus layer reward of the block at slot, in gwei."""
        return int(self.get(f"/eth/v1/beacon/rewards/blocks/{slot}")["data"]["total"])

    def execution_payload(self, slot):
        return self.get(f"/eth/v2/beacon/blocks/{slot}")["data"]["message"]["body"]["execution_payload"]

    def block_header(self, slot):
        """Header at slot, or None if the slot is empty (missed)."""
        res = self.get(f"/eth/v1/beacon/headers/{slot}", allow_404=True)
        return None if res is None else res["data"]


class ExecutionClient:
    def __init__(self, url, timeout=10):
        self.url = url
        self.timeout = timeout
        self.session = requests.Session()
        self._id = 0

    def call(self, method, params=None):
        self._id += 1
        try:
            r = self.session.post(self.url, timeout=self.timeout, json={
                "jsonrpc": "2.0", "id": self._id, "method": method, "params": params or []})
        except requests.RequestException as e:
            raise ApiError(f"{type(e).__name__}: {e}") from e
        if r.status_code != 200:
            raise ApiError(f"{method} -> HTTP {r.status_code}: {r.text[:200]}")
        body = r.json()
        if "error" in body:
            raise ApiError(f"{method} -> {body['error']}")
        return body["result"]

    def syncing(self):
        return self.call("eth_syncing")  # False, or a progress object

    def latest_block(self):
        return self.call("eth_getBlockByNumber", ["latest", False])

    def peer_count(self):
        return int(self.call("net_peerCount"), 16)

    def block_with_txs(self, number):
        return self.call("eth_getBlockByNumber", [hex(number), True])

    def block_receipts(self, number):
        return self.call("eth_getBlockReceipts", [hex(number)])

    def version(self):
        return self.call("web3_clientVersion")
