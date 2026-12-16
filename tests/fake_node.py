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
        self.sync = {}             # period -> set of indices
        self.mev = True
        self.duties_fail = False   # past epochs: some clients do not serve proposer duties
        # node_exporter state; counters advance by the given rates per call
        self.cpu = {"idle": 1000.0, "iowait": 10.0, "user": 100.0, "system": 50.0}
        self.cpu_rates = {"idle": 7.0, "iowait": 0.5, "user": 2.0, "system": 0.5}  # per scrape, 10 s, 1 CPU
        self.io_time = 100.0
        self.io_rate = 1.0
        self.disk_size = 2_000_000_000_000
        self.disk_avail = 800_000_000_000
        self.boot_time = 1_700_000_000
        self.kernel = "6.1.0-27-amd64"
        self.nvme_wear = 0.07
        self.nvme_media_errors = 0
        self.config_client = "nethermind"
        self.cpu_temp = 55.0
        self.nvme_temp = 45.0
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
                p = self.path.split("?")[0]
                if p == "/metrics":
                    return self._metrics()
                if node.down:
                    return self._send(503, {"message": "down"})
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
                    if node.duties_fail:
                        return self._send(400, {"message": "epoch out of range"})
                    ep = int(p.rsplit("/", 1)[1])
                    return self._send(200, {"data": [{"slot": str(s), "validator_index": str(i), "pubkey": "0x"}
                                                     for s, i in node.duties.get(ep, [])]})
                if p.startswith("/eth/v1/beacon/rewards/blocks/"):
                    return self._send(200, {"data": {"proposer_index": "0", "total": "31000000"}})
                if p.startswith("/eth/v2/beacon/blocks/"):
                    fr = "0x" + "bb" * 20 if node.mev else "0x" + "fe" * 20
                    return self._send(200, {"data": {"message": {"body": {"execution_payload": {
                        "block_number": "21000100", "fee_recipient": fr, "base_fee_per_gas": "1000000000"}}}}})
                if p.startswith("/eth/v1/beacon/headers/"):
                    slot = int(p.rsplit("/", 1)[1])
                    if slot in node.missed_slots:
                        return self._send(404, {"message": "not found"})
                    prop = next((i for d in node.duties.values() for s, i in d if s == slot), 0)
                    return self._send(200, {"data": {"header": {"message": {"proposer_index": str(prop)}}}})
                self._send(404, {"message": "unknown " + p})

            def _metrics(self):
                for k, v in node.cpu_rates.items():
                    node.cpu[k] += v
                node.io_time += node.io_rate
                lines = ["# HELP node_cpu_seconds_total Seconds the CPUs spent in each mode.",
                         "# TYPE node_cpu_seconds_total counter"]
                lines += [f'node_cpu_seconds_total{{cpu="0",mode="{k}"}} {v}' for k, v in node.cpu.items()]
                lines += ["node_load1 0.8",
                          "node_memory_MemTotal_bytes 3.2e+10", "node_memory_MemAvailable_bytes 1.6e+10",
                          "node_memory_SwapTotal_bytes 0", "node_memory_SwapFree_bytes 0",
                          f'node_filesystem_size_bytes{{device="/dev/nvme0n1p2",fstype="ext4",mountpoint="/"}} {node.disk_size}',
                          f'node_filesystem_avail_bytes{{device="/dev/nvme0n1p2",fstype="ext4",mountpoint="/"}} {node.disk_avail}',
                          'node_filesystem_size_bytes{device="tmpfs",fstype="tmpfs",mountpoint="/run"} 1e9',
                          'node_filesystem_avail_bytes{device="tmpfs",fstype="tmpfs",mountpoint="/run"} 1e9',
                          f'node_disk_io_time_seconds_total{{device="nvme0n1"}} {node.io_time}',
                          'node_disk_io_time_seconds_total{device="loop0"} 5',
                          "node_timex_sync_status 1", "node_timex_offset_seconds 0.002",
                          f"node_boot_time_seconds {node.boot_time}",
                          'node_hwmon_chip_names{chip="platform_coretemp_0",chip_name="coretemp"} 1',
                          'node_hwmon_chip_names{chip="nvme_nvme0",chip_name="nvme"} 1',
                          f'node_hwmon_temp_celsius{{chip="platform_coretemp_0",sensor="temp1"}} {node.cpu_temp}',
                          f'node_hwmon_temp_celsius{{chip="platform_coretemp_0",sensor="temp2"}} {node.cpu_temp - 5}',
                          f'node_hwmon_temp_celsius{{chip="nvme_nvme0",sensor="temp1"}} {node.nvme_temp}',
                          f'node_hwmon_temp_celsius{{chip="nvme_nvme0",sensor="temp2"}} {node.nvme_temp + 3}',
                          'smartmon_temperature_celsius_raw_value{disk="/dev/sda",type="sat"} 38',
                          f'node_uname_info{{machine="x86_64",nodename="n",release="{node.kernel}",sysname="Linux",version="#1"}} 1',
                          'node_os_info{name="Debian GNU/Linux",pretty_name="Debian GNU/Linux 12 (bookworm)"} 1',
                          'node_dmi_info{bios_date="01/02/2025",bios_version="1.10",product_name="NUC 13",'
                          'system_vendor="ASUS",product_serial="XYZ"} 1',
                          'node_network_speed_bytes{device="enp1s0"} 1.25e+08',
                          'node_network_speed_bytes{device="veth12"} 1.25e+09',
                          'node_nvme_info{device="nvme0",firmware_revision="4B2QJXD7",model="Samsung SSD 990 PRO 2TB",'
                          'serial="S7XX",state="live"} 1',
                          f'nvme_percentage_used_ratio{{device="nvme0"}} {node.nvme_wear}',
                          'nvme_available_spare_ratio{device="nvme0"} 1',
                          f'nvme_media_errors_total{{device="nvme0"}} {node.nvme_media_errors}',
                          'nvme_critical_warning_total{device="nvme0"} 0',
                          'nvme_power_on_hours_total{device="nvme0"} 12345',
                          'nvme_data_units_written_total{device="nvme0"} 3.5e+08',
                          'smartmon_device_smart_healthy{disk="/dev/sda",type="sat"} 1',
                          f'staking_config_info{{source="rocketpool",key="root.executionClient",value="{node.config_client}"}} 1',
                          'staking_config_info{source="rocketpool",key="alertmanager.discordWebhookURL",value="<set>"} 1',
                          'staking_container_info{name="rocketpool_eth1",image="nethermind/nethermind:1.31.4"} 1']
                body = ("\n".join(lines) + "\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"null")
                p = self.path
                if p == "/":  # execution JSON-RPC
                    if node.down:
                        return self._send(503, {})
                    m = body["method"]
                    if m == "eth_getBlockByNumber" and body["params"][1] is True:
                        txs = [{"from": "0x" + "11" * 20, "to": "0x" + "22" * 20, "value": hex(10**18)},
                               {"from": "0x" + "bb" * 20, "to": "0x" + "fe" * 20, "value": hex(5 * 10**16)}]
                        if not node.mev:
                            txs = txs[:1]
                        return self._send(200, {"jsonrpc": "2.0", "id": body["id"],
                                                "result": {"number": hex(21000100), "transactions": txs}})
                    if m == "eth_getBlockReceipts":
                        # 2 txs: 1,000,000 gas at +2 gwei tip and 500,000 gas at +4 gwei -> 0.004 ETH
                        rec = [{"gasUsed": hex(1_000_000), "effectiveGasPrice": hex(3 * 10**9)},
                               {"gasUsed": hex(500_000), "effectiveGasPrice": hex(5 * 10**9)}]
                        return self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": rec})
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
                           for pk, (i, st, eb) in node.validators.items()
                           if pk in body["ids"] or str(i) in body["ids"]]
                    return self._send(200, {"data": out})
                if p.startswith("/eth/v1/validator/liveness/"):
                    return self._send(200, {"data": [{"index": i, "is_live": int(i) not in node.not_live}
                                                     for i in body]})
                if p.startswith("/eth/v1/validator/duties/sync/"):
                    period = int(p.rsplit("/", 1)[1]) // 256
                    members = node.sync.get(period, set())
                    return self._send(200, {"data": [{"validator_index": i, "pubkey": "0x"}
                                                     for i in body if int(i) in members]})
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
