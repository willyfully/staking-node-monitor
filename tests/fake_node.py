"""A tiny fake beacon node + execution client for tests."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeNode:
    def __init__(self, genesis_time):
        self.genesis = genesis_time
        self.head_lag = 0
        self.peers = 80
        self.optimistic = False
        self.down = False
        self.ec_head_age = 5
        self.ec_peers = 50
        self.validators = {}       # pubkey -> (index, status, effective_balance)
        self.not_live = set()      # indices not live
        self.duties = {}           # epoch -> [(slot, index)]
        self.missed_slots = set()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()

    def slot(self):
        return int((time.time() - self.genesis) // 12)

    def _handler(node):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if node.down:
                    return self._send(503, {"message": "down"})
                p = self.path.split("?")[0]
                head = node.slot() - node.head_lag
                if p == "/eth/v1/node/syncing":
                    return self._send(200, {"data": {"head_slot": str(head), "sync_distance": str(node.head_lag),
                                                     "is_syncing": node.head_lag > 32,
                                                     "is_optimistic": node.optimistic, "el_offline": False}})
                if p == "/eth/v1/node/peer_count":
                    return self._send(200, {"data": {"connected": str(node.peers)}})
                if p == "/eth/v1/node/version":
                    return self._send(200, {"data": {"version": "FakeBeacon/v1.0"}})
                if p == "/eth/v1/beacon/genesis":
                    return self._send(200, {"data": {"genesis_time": str(node.genesis)}})
                if p == "/eth/v1/config/spec":
                    return self._send(200, {"data": {"SECONDS_PER_SLOT": "12", "SLOTS_PER_EPOCH": "32"}})
                if p.startswith("/eth/v1/validator/duties/proposer/"):
                    ep = int(p.rsplit("/", 1)[1])
                    return self._send(200, {"data": [{"slot": str(s), "validator_index": str(i), "pubkey": "0x"}
                                                     for s, i in node.duties.get(ep, [])]})
                if p.startswith("/eth/v1/beacon/headers/"):
                    slot = int(p.rsplit("/", 1)[1])
                    if slot in node.missed_slots:
                        return self._send(404, {"message": "not found"})
                    prop = next((i for d in node.duties.values() for s, i in d if s == slot), 0)
                    return self._send(200, {"data": {"header": {"message": {"proposer_index": str(prop)}}}})
                self._send(404, {"message": "unknown " + p})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"null")
                p = self.path
                if p == "/":  # execution JSON-RPC
                    if node.down:
                        return self._send(503, {})
                    m = body["method"]
                    res = {"eth_syncing": False,
                           "eth_getBlockByNumber": {"number": hex(21_000_000),
                                                    "timestamp": hex(int(time.time() - node.ec_head_age))},
                           "net_peerCount": hex(node.ec_peers),
                           "web3_clientVersion": "FakeGeth/v1.0"}[m]
                    return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": res})
                if node.down:
                    return self._send(503, {"message": "down"})
                if p == "/eth/v1/beacon/states/head/validators":
                    out = [{"index": str(i), "status": st,
                            "validator": {"pubkey": pk, "effective_balance": str(eb)}}
                           for pk, (i, st, eb) in node.validators.items() if pk in body["ids"]]
                    return self._send(200, {"data": out})
                if p.startswith("/eth/v1/validator/liveness/"):
                    return self._send(200, {"data": [{"index": i, "is_live": int(i) not in node.not_live}
                                                     for i in body]})
                if p.startswith("/eth/v1/beacon/rewards/attestations/"):
                    ideal = [{"effective_balance": "32000000000", "head": "800", "target": "1500",
                              "source": "800", "inactivity": "0"}]
                    total = []
                    for i in body:
                        if int(i) in node.not_live:
                            total.append({"validator_index": i, "head": "0", "target": "-1500", "source": "-800"})
                        else:
                            total.append({"validator_index": i, "head": "780", "target": "1500", "source": "800"})
                    return self._send(200, {"data": {"ideal_rewards": ideal, "total_rewards": total}})
                self._send(404, {"message": "unknown " + p})
        return H
