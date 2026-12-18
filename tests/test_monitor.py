import json
import os
import tempfile
import time
import unittest

from node_monitor.config import ClientPair, Config, Host, ValidatorGroup
from node_monitor.main import Monitor
from node_monitor.notify import _split
from node_monitor.report import build_report
from node_monitor.store import Store
from node_monitor.validators import discover_pubkeys
from tests.fake_node import FakeNode


def pk(n):
    return "0x" + f"{n:02x}" * 48


class Recorder:
    def __init__(self):
        self.msgs = []

    def send(self, level, title, text, html=None, is_report=False, attachments=None):
        self.msgs.append((level, title, text, html))
        self.attachments = attachments

    def levels(self):
        return [m[0] for m in self.msgs]

    def clear(self):
        self.msgs = []


def write_keystores(root, keys):
    """Lighthouse-style layout: validators/<pubkey>/voting-keystore.json."""
    for k in keys:
        d = os.path.join(root, "lighthouse", "validators", k)
        os.makedirs(d)
        with open(os.path.join(d, "voting-keystore.json"), "w") as f:
            json.dump({"pubkey": k[2:], "crypto": {"checksum": {"message": "ab" * 32}}, "version": 4}, f)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        genesis = int(time.time()) - 1000 * 384 - 20 * 12  # mid-epoch 1000
        self.primary = FakeNode(genesis)
        self.fallback = FakeNode(genesis)
        self.tmp = tempfile.mkdtemp()
        rp_keys = [pk(1), pk(2), pk(3), pk(4)]
        write_keystores(os.path.join(self.tmp, "rp1"), rp_keys)
        with open(os.path.join(self.tmp, "hd_keys.txt"), "w") as f:
            f.write(f"Validator pubkey: {pk(9)}\n")
        vals = {pk(1): (101, "active_ongoing", 32 * 10**9), pk(2): (102, "active_ongoing", 32 * 10**9),
                pk(3): (103, "active_ongoing", 32 * 10**9), pk(4): (104, "withdrawal_done", 0),
                pk(9): (109, "active_ongoing", 32 * 10**9)}
        for n in (self.primary, self.fallback):
            n.validators = dict(vals)
        cfg = Config(check_interval=60, database=":memory:")
        cfg.clients = [ClientPair("ecc", "primary", self.primary.url, self.primary.url),
                       ClientPair("hd", "fallback", self.fallback.url, self.fallback.url)]
        cfg.groups = [ValidatorGroup("rp1", keys_dir=os.path.join(self.tmp, "rp1")),
                      ValidatorGroup("hd", keys_command=f"cat {self.tmp}/hd_keys.txt")]
        cfg.hosts = [Host("ecc", self.primary.url + "/metrics")]
        self.cfg = cfg
        self.rec = Recorder()
        self.mon = Monitor(cfg, store=Store(":memory:"), notifier=self.rec)
        self.mon.ensure_clock()
        self.mon.store.set("next_report", 2**40)  # no report during tests

    def tearDown(self):
        self.primary.stop()
        self.fallback.stop()

    def test_discovery_from_dir_and_command(self):
        keys = discover_pubkeys(self.cfg.groups[0])
        self.assertEqual(keys, {pk(1), pk(2), pk(3), pk(4)})
        self.assertEqual(discover_pubkeys(self.cfg.groups[1]), {pk(9)})

    def test_client_incident_lifecycle(self):
        now = int(time.time())
        self.mon.check_clients(now)
        self.assertEqual(self.rec.msgs, [])
        self.primary.head_lag = 8
        self.mon.check_clients(now + 60)
        self.assertEqual(self.rec.msgs, [], "debounce: one failing check must not alert")
        self.mon.check_clients(now + 120)
        self.assertEqual(self.rec.levels(), ["warning"])
        self.assertIn("8 slots behind", self.rec.msgs[0][1])
        self.primary.down = True
        self.fallback.down = True
        self.mon.check_clients(now + 180)
        self.mon.check_clients(now + 240)
        self.assertIn("critical", self.rec.levels())
        self.primary.down = self.fallback.down = False
        self.primary.head_lag = 0
        self.rec.clear()
        self.mon.check_clients(now + 300)
        titles = [m[1] for m in self.rec.msgs]
        self.assertTrue(any(t.startswith("RESOLVED") for t in titles), titles)
        self.assertTrue(all(m[0] == "resolved" for m in self.rec.msgs))

    def test_validators_and_duties(self):
        self.cfg.thresholds.missed_epochs_before_alert = 2
        self.cfg.thresholds.clean_epochs_to_resolve = 2
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        statuses = {v["idx"]: v["status"] for v in self.mon.store.validators()}
        self.assertEqual(statuses[104], "withdrawal_done")
        self.assertEqual(len(statuses), 5)

        clock = self.mon.clock
        def at_epoch(e):  # a time 20 slots into epoch e
            return clock.slot_time(e * 32 + 20)

        e = clock.epoch()
        # Epoch e-1: one validator of rp1 missed; also a missed and a successful proposal
        self.primary.not_live = {102}
        self.primary.duties = {e - 1: [((e - 1) * 32 + 5, 101), ((e - 1) * 32 + 9, 109)]}
        self.primary.missed_slots = {(e - 1) * 32 + 5}
        self.mon.check_epochs(at_epoch(e))
        lv = self.rec.levels()
        self.assertIn("critical", lv)          # missed proposal
        self.assertIn("info", lv)              # block proposed
        proposed = [m for m in self.rec.msgs if "block proposed" in m[1]][0]
        self.assertIn("0.0810 ETH", proposed[1])          # 0.031 CL + 0.05 MEV
        self.assertIn("MEV", proposed[2])
        self.assertNotIn("warning", lv)        # one miss: not offline yet
        self.rec.clear()
        # second miss in a row for validator 102 -> offline -> warning
        self.mon.check_epochs(at_epoch(e + 1))
        self.assertEqual(self.rec.levels(), ["warning"])
        self.assertIn("1/3 validator(s) offline", self.rec.msgs[0][1])
        self.assertIn("validator 102  ×2", self.rec.msgs[0][2].replace("https://beaconcha.in/validator/102", "validator 102"))
        # everyone misses: they count as offline only at their second miss in a row
        self.primary.not_live = {101, 102, 103}
        self.rec.clear()
        self.mon.check_epochs(at_epoch(e + 2))
        self.assertEqual(self.rec.msgs, [])
        self.mon.check_epochs(at_epoch(e + 3))
        self.assertEqual(len(self.rec.msgs), 1, [m[1] for m in self.rec.msgs])
        self.assertIn("2 more validator(s) offline — 3/3 offline", self.rec.msgs[0][1])
        self.assertIn("0/3 online", self.rec.msgs[0][2])
        self.rec.clear()
        self.mon.check_epochs(at_epoch(e + 4))
        self.assertEqual(self.rec.msgs, [])
        # recovery once nobody has been offline for 2 epochs, with the full total
        self.primary.not_live = set()
        base = e + 4
        self.mon.check_epochs(at_epoch(base + 1))
        self.mon.check_epochs(at_epoch(base + 2))
        self.assertEqual(self.rec.levels(), ["resolved"], [m[1] for m in self.rec.msgs])
        self.assertIn("missed attestation(s) by 3/3 validator(s)", self.rec.msgs[0][2])
        self.assertIn("Attestation rewards missed (penalties included):", self.rec.msgs[0][2])
        base = base + 2
        # processing the same epoch twice does nothing
        self.rec.clear()
        self.mon.check_epochs(at_epoch(base + 3) + 30)
        self.assertEqual(self.rec.msgs, [])

        rows = self.mon.store.q("SELECT * FROM epochs WHERE grp='rp1' AND ideal_gwei IS NOT NULL")
        self.assertTrue(rows)

        # status change: validator exits
        for n in (self.primary, self.fallback):
            n.validators[pk(3)] = (103, "exited_unslashed", 32 * 10**9)
        self.mon.check_clients(now)
        self.mon.refresh_validators(now + 10, force=True)
        self.assertTrue(any("active_ongoing → exited_unslashed" in m[1] for m in self.rec.msgs))

        # report renders
        text, html = build_report(self.mon.store, self.cfg, now=at_epoch(base + 4))
        self.assertIn("VALIDATORS", text)
        self.assertIn("rp1: 2 active, 2 exited", text)
        self.assertNotIn("SLASHED", text)
        self.assertIn("rp1: 2 active", text)
        self.assertIn("<table", html)
        self.assertIn("Alert thresholds", text)
        order = [text.index(x) for x in ("VALIDATORS", "CLIENTS", "MACHINES", "EXPLANATIONS",
                                         "INCIDENTS (last 24h)", "JOURNAL (last 7 days)")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Missed rewards ETH (attest.)", text)
        self.assertIn("Missed rewards ETH (blocks est.)", text)
        self.assertIn("Missed rewards, all groups: 24h", text)
        self.assertIn("Disk space: warning at 85%, critical at 95%", text)
        self.assertIn("Offline after 2 missed attestations in a row", text)
        self.assertIn("<b>Alert thresholds</b>", html)
        out = os.environ.get("REPORT_OUT")
        if out:
            with open(out + ".txt", "w") as f:
                f.write(text)
            with open(out + ".html", "w") as f:
                f.write(html)

    def test_hosts(self):
        now = int(time.time())
        self.mon.check_hosts(now)
        self.mon.check_hosts(now + 10)
        h = self.mon.host_last["ecc"]
        self.assertAlmostEqual(h["iowait_pct"], 5.0, places=1)
        self.assertAlmostEqual(h["cpu_pct"], 25.0, places=1)
        self.assertAlmostEqual(h["disk_util_pct"], 10.0, places=1)
        self.assertEqual(len(h["disks"]), 1)           # tmpfs ignored
        self.assertAlmostEqual(h["disks"][0]["used_pct"], 60.0)
        self.assertEqual(h["cpu_temp"], 55.0)
        self.assertEqual(h["disk_temps"], {"nvme0": 48.0, "sda": 38.0})
        self.assertEqual(self.rec.msgs, [])
        # disk fills to 96%, iowait goes up, NVMe overheats: alert only after 5 checks
        self.primary.disk_avail = 80_000_000_000
        self.primary.nvme_temp = 72.0
        self.primary.cpu_rates = {"idle": 3.0, "iowait": 5.0, "user": 1.5, "system": 0.5}
        for i in range(4):
            self.mon.check_hosts(now + 20 + 10 * i)
        self.assertEqual(self.rec.msgs, [])
        self.mon.check_hosts(now + 60)
        titles = sorted(m[1] for m in self.rec.msgs)
        self.assertEqual(len(titles), 3, titles)
        self.assertTrue(any("disk nvme0 temperature 75°C" in t for t in titles), titles)
        self.assertIn("critical", self.rec.levels())
        self.assertTrue(any("disk / 96% full" in t for t in titles))
        self.assertTrue(any("iowait 50%" in t for t in titles))
        # host detail appears in client alerts
        self.assertIn("host ecc: CPU", self.rec.msgs[0][2])
        # recovery + reboot
        self.rec.clear()
        self.primary.disk_avail = 800_000_000_000
        self.primary.nvme_temp = 45.0
        self.primary.cpu_rates = {"idle": 7.0, "iowait": 0.5, "user": 2.0, "system": 0.5}
        self.primary.boot_time += 3600
        self.mon.check_hosts(now + 70)
        lv = sorted(self.rec.levels())
        self.assertEqual(lv, ["info", "resolved", "resolved", "resolved"])
        # report with disk forecast: simulate 7 days of growth 50 GB/day
        for day in range(8):
            self.mon.store.x("INSERT INTO host_disks VALUES (?,?,?,?,?,?)",
                             (now - (7 - day) * 86400, "ecc", "/", 2_000_000_000_000,
                              1_000_000_000_000 - day * 50_000_000_000, 50.0 + day * 2.5))
        text, html = build_report(self.mon.store, self.cfg, now=now + 100)
        self.assertIn("MACHINES", text)
        self.assertIn("Disk (system, /): ", text)
        self.assertIn("growth +50.0 GB/day over 7 days", text)
        self.assertIn("full in ~13 days", text)
        self.assertIn("75°C", text)          # disk temperature max over the window
        out = os.environ.get("REPORT_OUT")
        if out:
            with open(out + "_hosts.txt", "w") as f:
                f.write(text)

    def test_upcoming_duties_and_local_block_reward(self):
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        clock = self.mon.clock
        e = clock.epoch(now)
        period = e // 256
        future_slot = (e + 1) * 32 + 3
        self.primary.duties = {e + 1: [(future_slot, 103)], e: [(e * 32, 101)]}  # past slot ignored
        self.primary.sync = {period: {109}, period + 1: {101}}
        self.mon.check_upcoming(now)
        titles = [m[1] for m in self.rec.msgs]
        self.assertEqual(len(titles), 3, titles)
        self.assertTrue(any(f"proposal assigned (validator 103, slot {future_slot})" in t for t in titles))
        self.assertTrue(any("validator 109 now in the sync committee" in t for t in titles))
        self.assertTrue(any("validator 101 selected for the sync committee" in t for t in titles))
        # same epoch again, then next epoch: nothing new
        self.rec.clear()
        self.mon.check_upcoming(now + 1)
        self.mon.check_upcoming(clock.slot_time((e + 1) * 32 + 1))
        self.assertEqual(self.rec.msgs, [])
        # locally built block: priority fees
        self.primary.mev = False
        self.primary.duties = {e + 1: [(future_slot, 103)]}
        self.mon.check_epochs(clock.slot_time((e + 2) * 32 + 20))
        proposed = [m for m in self.rec.msgs if "block proposed" in m[1]][0]
        self.assertIn("0.0350 ETH", proposed[1])          # 0.031 CL + 0.004 fees
        self.assertIn("priority fees", proposed[2])
        text, _ = build_report(self.mon.store, self.cfg, now=clock.slot_time((e + 3) * 32))
        self.assertIn("0.03500", text)

    def test_manual_keys_and_indices(self):
        keys_file = os.path.join(self.tmp, "watch.txt")
        with open(keys_file, "w") as f:
            f.write("# watched validators\n102\n")
        self.cfg.groups = [ValidatorGroup("watch", keys=f"{pk(1)}, {pk(77)}", indices="109, 999",
                                          keys_file=keys_file)]
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        got = {v["pubkey"]: (v["idx"], v["status"]) for v in self.mon.store.validators("watch")}
        self.assertEqual(got[pk(1)], (101, "active_ongoing"))
        self.assertEqual(got[pk(2)], (102, "active_ongoing"))      # from index in file
        self.assertEqual(got[pk(9)], (109, "active_ongoing"))      # from inline index
        self.assertEqual(got[pk(77)], (None, "not_deposited"))
        self.assertTrue(any("unknown validator index(es) [999]" in m[1] for m in self.rec.msgs))

    def test_config_one_key_per_line(self):
        from node_monitor.config import load_config
        path = os.path.join(self.tmp, "c.ini")
        with open(path, "w") as f:
            f.write(f"""[client:a]
beacon_url = http://x:5052
execution_url = http://x:8545

[validators:w]
keys =
{pk(1)}
  {pk(2)},
{pk(3)[2:]} ; without 0x
indices =
123
456, 789
keys_dir = /tmp
""")
        g = load_config(path).groups[0]
        from node_monitor.validators import discover
        g.keys_dir = ""
        keys, idx = discover(g)
        self.assertEqual(keys, {pk(1), pk(2), pk(3)})
        self.assertEqual(idx, {123, 456, 789})

    def test_renamed_host_incident_closed(self):
        store = self.mon.store
        store.open_incident("host:oldname:memory", "warning", "host oldname: memory", "", 1)
        store.open_incident("host:ecc:memory", "warning", "host ecc: memory", "", 1)
        Monitor(self.cfg, store=store, notifier=self.rec)
        self.assertEqual([r["key"] for r in store.open_incidents()], ["host:ecc:memory"])

    def test_check_config(self):
        import contextlib
        import io
        from node_monitor.main import check_config
        path = os.path.join(self.tmp, "old.ini")
        with open(path, "w") as f:
            f.write("[general]\ncheck_interval = 60\n[thresholds]\ncritical_missed_ratio = 0.5\n"
                    "[client:a]\nbeacon_url = http://x\nexecution_url = http://y\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            check_config(path)
        text = out.getvalue()
        self.assertIn("[thresholds] missed_epochs_before_alert = 1", text)
        self.assertIn("[thresholds] critical_missed_ratio", text.split("Obsolete")[1])
        self.assertNotIn("check_interval", text)

    def test_report_time_change_reschedules(self):
        from datetime import datetime, timezone
        store = self.mon.store
        store.set("next_report", None)
        store.x("DELETE FROM kv WHERE key='next_report'")
        now = int(datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc).timestamp())
        self.cfg.daily_report_time = "07:00"
        self.mon.maybe_report(now)
        self.assertEqual(store.get("next_report"), now + 3600)
        self.cfg.daily_report_time = "06:30"
        self.mon.maybe_report(now)
        self.assertEqual(store.get("next_report"), now + 1800)

    def test_isolated_misses_do_not_alert(self):
        self.cfg.thresholds.missed_epochs_before_alert = 2
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        clock = self.mon.clock
        e = clock.epoch()
        # a different validator misses each epoch: nobody misses twice in a row
        for i, idx in enumerate([101, 102, 103, 101, 102, 103]):
            self.primary.not_live = {idx}
            self.mon.check_epochs(clock.slot_time((e + i) * 32 + 20))
        self.assertEqual([m for m in self.rec.msgs if "offline" in m[1]], [])

    def test_syncing_clients_have_no_lag(self):
        from node_monitor.checks import check_consensus, describe_cc, describe_ec
        self.primary.head_lag = 5000  # fake node reports is_syncing above 32 slots
        cc = check_consensus(self.mon.beacons["ecc"], self.mon.clock, self.cfg.thresholds)
        self.assertIsNone(cc["lag"])
        self.assertIn("syncing", cc["problems"][0])
        self.assertIn("n/a (syncing)", describe_cc(cc))
        ec = {"reachable": True, "lag": None, "block_number": 1, "peers": 3, "problems": []}
        self.assertIn("n/a (syncing)", describe_ec(ec))

    def test_inventory_journal_and_drives(self):
        now = int(time.time())
        self.mon.check_hosts(now)
        self.mon.check_hosts(now + 60)
        h = self.mon.host_last["ecc"]
        inv = h["inventory"]
        self.assertEqual(inv["kernel"], "6.1.0-27-amd64")
        self.assertEqual(inv["hardware"], "ASUS NUC 13")
        self.assertEqual(inv["network enp1s0"], "1000 Mbit/s")
        self.assertNotIn("network veth12", inv)
        self.assertEqual(inv["drive nvme0"], "Samsung SSD 990 PRO 2TB firmware 4B2QJXD7")
        self.assertFalse(any("XYZ" in v or "S7XX" in v for v in inv.values()))
        nvme = h["drives"]["nvme0"]
        self.assertAlmostEqual(nvme["wear_pct"], 7.0)
        self.assertEqual(nvme["power_on_hours"], 12345)
        self.assertAlmostEqual(nvme["written_tb"], 179.2)
        self.assertEqual(nvme["model"], "Samsung SSD 990 PRO 2TB")
        self.assertTrue(h["drives"]["sda"]["healthy"])
        cats = [r["category"] for r in self.mon.store.journal(0)]
        self.assertIn("inventory", cats)
        self.assertEqual(self.rec.msgs, [])
        # kernel upgrade, client switched, a media error: journal + messages
        self.primary.kernel = "6.1.0-28-amd64"
        self.primary.config_client = "geth"
        self.primary.nvme_media_errors = 2
        self.mon.check_hosts(now + 120)
        texts = [r["text"] for r in self.mon.store.journal(0)]
        self.assertIn("kernel: 6.1.0-27-amd64 → 6.1.0-28-amd64", texts)
        self.assertIn("config rocketpool:root.executionClient: nethermind → geth", texts)
        self.assertIn("disk nvme0: media errors 0 → 2", texts)
        titles = [m[1] for m in self.rec.msgs]
        self.assertIn("host ecc: 2 configuration change(s)", titles)
        self.assertIn("host ecc: disk nvme0: media errors 0 → 2", titles)
        # worn-out drive alert after the usual 5 checks
        self.rec.clear()
        self.primary.nvme_wear = 0.85
        for i in range(5):
            self.mon.check_hosts(now + 180 + 60 * i)
        self.assertTrue(any("worn out at 85%" in m[1] for m in self.rec.msgs), [m[1] for m in self.rec.msgs])
        # report shows inventory, drive health and journal
        self.mon.store.add_journal(now + 500, "note", "cleaned the fan", host="ecc", source="manual")
        text, html = build_report(self.mon.store, self.cfg, now=now + 600)
        self.assertIn("Debian GNU/Linux 12 (bookworm) · kernel 6.1.0-28-amd64", text)
        self.assertIn("Drive nvme0 (Samsung SSD 990 PRO 2TB): wear 7%", text)
        self.assertIn("[NOTE] ecc: cleaned the fan", text)
        self.assertIn("Journal (last 7 days)", html)

    def test_versions_rollup_and_prune(self):
        from node_monitor.rollup import rollup
        now = int(time.time())
        self.mon.check_clients(now)
        rows = self.mon.store.journal(0)
        self.assertTrue(any(r["category"] == "version" for r in rows))
        # version change
        self.mon.store.set("version:ecc:cc", "FakeBeacon/v0.9")
        self.mon.check_clients(now + 60)
        self.assertIn("consensus client FakeBeacon/v0.9 → FakeBeacon/v1.0",
                      [r["text"] for r in self.mon.store.journal(0)])
        self.assertIn("ecc (primary) consensus client updated", [m[1] for m in self.rec.msgs])
        # rollup of old samples, then pruning keeps aggregates and events
        store = self.mon.store
        old = now - 100 * 86400
        old -= old % 3600
        for i in range(60):
            store.x("INSERT INTO client_samples VALUES (?,?,?,?,?,?,?,?,?)",
                    (old + 60 * i, "ecc", "cc", 1 if i else 0, 1, i % 3, 70 + i % 5, "v", ""))
            store.x("INSERT INTO host_samples(ts, host, reachable, cpu_pct, mem_pct) VALUES (?,?,?,?,?)",
                    (old + 60 * i, "ecc", 1, 10 + i % 10, 50))
        store.set("rollup_hour", old)
        done = rollup(store, old + 7200)
        self.assertEqual(done, 1)
        agg = store.q("SELECT * FROM client_hourly WHERE hour=?", (old,))[0]
        self.assertEqual((agg["n"], agg["ok_n"], agg["lag_max"], agg["peers_min"]), (60, 59, 2, 70))
        host = store.q("SELECT * FROM host_hourly WHERE hour=?", (old,))[0]
        self.assertEqual(host["n"], 60)
        store.add_journal(old, "note", "old note", source="manual")
        store.set("rollup_hour", now)
        store.prune(90)
        self.assertEqual(store.q("SELECT COUNT(*) n FROM client_samples WHERE ts<?", (now - 90 * 86400,))[0]["n"], 0)
        self.assertEqual(store.q("SELECT COUNT(*) n FROM client_hourly")[0]["n"], 1)
        self.assertEqual(len(store.journal(0, old + 1)), 1)

    def test_note_cli(self):
        import contextlib
        import io
        from node_monitor.main import main
        db = os.path.join(self.tmp, "m.db")
        ini = os.path.join(self.tmp, "n.ini")
        with open(ini, "w") as f:
            f.write(f"[general]\ndatabase = {db}\n[client:a]\nbeacon_url = http://x\nexecution_url = http://y\n")
        main(["-c", ini, "--note", "Cleaned fan and heatsink", "--host", "jb", "--at", "2026-12-14 10:30"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["-c", ini, "--journal", "100000"])
        self.assertIn("2026-12-14 10:30 UTC [note] jb: Cleaned fan and heatsink", out.getvalue())

    def test_proxmox_host_and_container(self):
        from node_monitor.hosts import disk_health, parse_metrics, strip_host_hardware, temperatures
        text = """node_hwmon_temp_celsius{chip="0000:00:08_1_0000:0c:00_0",sensor="temp1"} 50
node_hwmon_temp_celsius{chip="nvme_nvme0",sensor="temp1"} 51.85
node_hwmon_temp_celsius{chip="pci0000:00_0000:00:18_3",sensor="temp1"} 61.375
node_hwmon_temp_celsius{chip="pci0000:00_0000:00:18_3",sensor="temp3"} 60.875
nvme_percentage_used_ratio{device="nvme0n1"} 0.07
smartmon_device_smart_healthy{disk="/dev/nvme0",type="nvme"} 1
"""
        m = parse_metrics(text)
        cpu, disks = temperatures(m)
        self.assertEqual(cpu, 61.375)                  # AMD k10temp found without chip names
        self.assertEqual(disks, {"nvme0": 51.85})
        drives = disk_health(m)
        self.assertEqual(list(drives), ["nvme0"])      # nvme0n1 and /dev/nvme0 merged
        self.assertAlmostEqual(drives["nvme0"]["wear_pct"], 7.0)
        self.assertTrue(drives["nvme0"]["healthy"])
        s = {"cpu_temp": cpu, "disk_temps": disks, "disk_temp": 51.85, "drives": drives,
             "inventory": {"kernel": "6.8", "hardware": "X", "drive nvme0": "Y", "config a:b": "c"}}
        strip_host_hardware(s)
        self.assertEqual((s["cpu_temp"], s["disk_temps"], s["drives"]), (None, {}, {}))
        self.assertEqual(s["inventory"], {"kernel": "6.8", "config a:b": "c"})
        # a container host: no temperature alert, no temperature rows in the report
        self.cfg.hosts[0].container_of = "proxmox-000"
        self.primary.nvme_temp = 80.0
        now = int(time.time())
        for i in range(6):
            self.mon.check_hosts(now + 60 * i)
        self.assertFalse(any("temperature" in m[1] for m in self.rec.msgs))
        text, _ = build_report(self.mon.store, self.cfg, now=now + 400)
        self.assertIn("container on proxmox-000", text)
        self.assertNotIn("CPU temp", text.split("MACHINES")[1].split("VALIDATORS")[0])

    def test_backup(self):
        import sqlite3
        folder = os.path.join(self.tmp, "backups")
        self.mon.store.add_journal(1, "note", "keep me", source="manual")
        for day in range(5):
            path = self.mon.store.backup(folder, keep=3, now=1797000000 + day * 86400)
        files = sorted(os.listdir(folder))
        self.assertEqual(len(files), 3)
        self.assertTrue(path.endswith(files[-1]))
        db = sqlite3.connect(path)
        self.assertEqual(db.execute("SELECT text FROM journal").fetchone()[0], "keep me")
        # daily hook: failures raise a warning instead of crashing
        self.cfg.backup_dir = "/proc/forbidden"
        self.mon.daily_backup(1797000000)
        self.assertTrue(any("Database backup failed" in m[1] for m in self.rec.msgs))

    def test_timezone(self):
        from datetime import datetime, timezone
        from node_monitor import timeutil
        try:
            self.cfg.timezone = "Europe/Paris"
            timeutil.set_timezone(self.cfg.timezone)
            store = self.mon.store
            store.x("DELETE FROM kv WHERE key IN ('next_report', 'report_time')")
            now = int(datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc).timestamp())  # 06:00 in Paris
            self.cfg.daily_report_time = "07:00"
            self.mon.maybe_report(now)
            self.assertEqual(store.get("next_report"), now + 3600)    # 07:00 Paris = 06:00 UTC in winter
            self.assertEqual(timeutil.fmt(now), "2026-12-16 06:00 CET")
            summer = int(datetime(2026, 7, 1, 5, 0, tzinfo=timezone.utc).timestamp())
            self.assertEqual(timeutil.fmt(summer), "2026-07-01 07:00 CEST")
            self.assertEqual(timeutil.parse("2026-12-16 07:00"), now + 3600)
            self.assertIsNotNone(timeutil.resolve("local"))
        finally:
            timeutil.set_timezone("UTC")

    def test_report_only_alerts_and_highlighting(self):
        self.cfg.report_only_alerts = {"memory", "disk_temp"}
        self.primary.nvme_temp = 80.0      # disk_temp: report only
        self.primary.disk_avail = 80e9     # disk 96%: still alerted
        now = int(time.time())
        for i in range(6):
            self.mon.check_hosts(now + 60 * i)
        titles = [m[1] for m in self.rec.msgs]
        self.assertFalse(any("temperature" in t for t in titles), titles)
        self.assertTrue(any("disk / 96% full" in t for t in titles), titles)
        keys = [r["key"] for r in self.mon.store.open_incidents()]
        self.assertIn("host:ecc:disk_temp:nvme0", keys)        # still recorded for the report
        text, html = build_report(self.mon.store, self.cfg, now=now + 400)
        temp_row = [line for line in text.splitlines() if line.strip().startswith("Disk temp")][0]
        self.assertTrue(temp_row.endswith("⚠"), temp_row)
        self.assertIn("⚠ Disk (system, /): 96% used", text)
        self.assertIn("color:#d93025;font-weight:bold", html)
        cpu_row = [line for line in text.splitlines() if line.strip().startswith("CPU %")][0]
        self.assertFalse(cpu_row.endswith("⚠"))

    def test_alert_at_first_miss(self):
        """Default: alert at the first miss, one message per epoch with new misses, recovery as
        soon as every validator has attested."""
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        clock = self.mon.clock
        e = clock.epoch()

        def epoch(n, missing):
            self.primary.not_live = set(missing)
            self.rec.clear()
            self.mon.check_epochs(clock.slot_time((e + n) * 32 + 20))
            return [m for m in self.rec.msgs if "offline" in m[1] or "RESOLVED" in m[1]]

        epoch(0, [])                                   # rewards for e-2: clean, nothing yet
        msgs = epoch(1, [101])
        self.assertEqual([m[0] for m in msgs], ["warning"])
        self.assertIn("1/3 validator(s) offline", msgs[0][1])
        self.assertEqual(epoch(2, [101]), [])          # same validator again: no new message
        msgs = epoch(3, [101, 102, 103])
        self.assertEqual(len(msgs), 1)
        self.assertIn("2 more validator(s) offline — 3/3 offline", msgs[0][1])
        msgs = epoch(4, [])                             # everyone attested: resolved at once
        self.assertEqual([m[0] for m in msgs], ["resolved"])
        self.assertIn("Attestation rewards missed", msgs[0][2])
        msgs = epoch(5, [102])                         # a new miss opens a new alert
        self.assertEqual([m[0] for m in msgs], ["warning"])

    def test_catch_up_after_stop(self):
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        clock = self.mon.clock
        e = clock.epoch()
        at = lambda n: clock.slot_time((e + n) * 32 + 20)  # noqa: E731
        self.mon.check_epochs(at(0))                       # running normally...
        self.primary.not_live = {102}                      # ...then stopped for 15 epochs
        self.primary.duties = {e + 5: [((e + 5) * 32 + 7, 109)]}
        self.rec.clear()
        self.mon.check_epochs(at(15))                      # restart: queue the gap
        queued = self.mon.store.get("backfill")["todo"]
        self.assertEqual(queued, list(range(e - 1, e + 13)))
        self.mon.backfill_step(at(15))                     # 10 epochs per check
        self.assertTrue(self.mon.store.get("backfill"))
        self.assertFalse(any(m[1].startswith("Catch-up") for m in self.rec.msgs))
        self.mon.backfill_step(at(15) + 60)
        self.assertIsNone(self.mon.store.get("backfill"))
        summary = [m for m in self.rec.msgs if m[1].startswith("Catch-up")]
        self.assertEqual(len(summary), 1, [m[1] for m in self.rec.msgs])
        self.assertIn("missed attestation(s), 1 block(s) proposed", summary[0][1])
        self.assertIn("rp1: 14 missed attestation(s) by 1 validator(s)", summary[0][2])
        self.assertIn("hd: block proposed by validator 109", summary[0][2])
        # backfilled epochs count in the statistics, at their own time
        rows = self.mon.store.q("SELECT ts, active FROM epochs WHERE grp='rp1' AND epoch=?", (e + 3,))
        self.assertEqual(rows[0]["active"], 3)
        self.assertEqual(rows[0]["ts"], clock.slot_time((e + 3) * 32))
        self.assertIn("catch-up", [r["category"] for r in self.mon.store.journal(0)])

    def test_catch_up_without_past_duties(self):
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.refresh_validators(now, force=True)
        clock = self.mon.clock
        e = clock.epoch()
        self.mon.check_epochs(clock.slot_time(e * 32 + 20))
        self.primary.duties = {e + 2: [((e + 2) * 32 + 4, 101)]}
        self.primary.duties_fail = True                    # duties endpoint refuses past epochs
        self.mon.check_epochs(clock.slot_time((e + 5) * 32 + 20))
        self.mon.backfill_step(clock.slot_time((e + 5) * 32 + 20))
        summary = [m for m in self.rec.msgs if m[1].startswith("Catch-up")][0]
        self.assertIn("rp1: block proposed by validator 101", summary[2])

    def test_key_changes_apply_at_start(self):
        now = int(time.time())
        self.mon.check_clients(now)
        self.mon.tick(now)
        self.assertEqual(len(self.mon.store.validators("hd")), 1)
        # config edited: hd now has two keys, rp1 loses one; a restart must apply it at once
        self.cfg.groups[1] = ValidatorGroup("hd", keys=f"{pk(9)}\n{pk(3)}")
        self.cfg.groups[0] = ValidatorGroup("rp1", keys=f"{pk(1)}\n{pk(2)}")
        restarted = Monitor(self.cfg, store=self.mon.store, notifier=self.rec)
        restarted.tick(now + 60)
        self.assertEqual(sorted(v["idx"] for v in self.mon.store.validators("hd")), [103, 109])
        self.assertEqual(sorted(v["idx"] for v in self.mon.store.validators("rp1")), [101, 102])
        # a group removed from the configuration is dropped
        self.cfg.groups = self.cfg.groups[:1]
        Monitor(self.cfg, store=self.mon.store, notifier=self.rec).tick(now + 120)
        self.assertEqual(self.mon.store.validators("hd"), [])

    def test_drive_line_since_and_stable_errors(self):
        from node_monitor import report
        store = self.mon.store
        now = int(time.time())
        base = {"model": "X", "wear_pct": 43.0, "spare_pct": 98.0, "media_errors": 13, "power_on_hours": 1,
                "written_tb": 1.0, "critical_warning": 0}
        store.add_disk_health(now - 4 * 86400, "jb", "nvme0", base)
        store.add_disk_health(now - 3600, "jb", "nvme0", {**base, "wear_pct": 44.0})
        report._TH["th"] = self.cfg.thresholds
        d = report.drive_health(store, "jb", now)[0]
        line = report._drive_line(d)
        self.assertIn("wear 44% (+1 pt since", line)
        self.assertIn("13 media errors,", line)
        self.assertFalse(report._drive_alert(d))           # 13 errors but none new: not red
        store.add_disk_health(now - 60, "jb", "nvme0", {**base, "wear_pct": 44.0, "media_errors": 15})
        d = report.drive_health(store, "jb", now)[0]
        self.assertIn("15 media errors, +2 since", report._drive_line(d))
        self.assertTrue(report._drive_alert(d))

    def test_bulk_config_changes_collapsed_and_digests_ignored(self):
        from node_monitor.report import collapse_journal
        now = int(time.time())
        rows = [{"id": n, "ts": now, "host": "vc", "category": "config", "source": "auto",
                 "text": f"config rp3:x{n}.containerTag: a:v1 → a:v2"} for n in range(30)]
        rows.insert(10, {"id": 99, "ts": now, "host": "vc", "category": "config", "source": "auto",
                         "text": "config rp3:root.version: v1.20.8 → v1.25.4"})
        rows.append({"id": 100, "ts": now + 500, "host": "vc", "category": "note", "source": "manual",
                     "text": "upgraded smartnode"})
        out = collapse_journal(rows)
        self.assertEqual(len(out), 2)
        self.assertTrue(out[0]["text"].startswith("31 configuration changes, e.g. rp3:root.version"))
        # a digest appearing next to an unchanged tag is not a change
        self.mon.track_inventory("vc", {"container a": "img:1.0"}, now)
        self.rec.clear()
        self.mon.track_inventory("vc", {"container a": "img:1.0@sha256:" + "ab" * 32}, now + 60)
        self.assertEqual(self.rec.msgs, [])

    def test_configuration_in_report_and_attachment(self):
        from node_monitor.report import configuration_text
        now = int(time.time())
        self.mon.check_hosts(now)
        self.mon.send_report(now + 60)
        text = self.rec.msgs[-1][2]
        self.assertIn("CONFIGURATION", text)
        self.assertIn("rocketpool_eth1: nethermind/nethermind:1.31.4", text)
        name, content = self.rec.attachments[0]
        self.assertTrue(name.startswith("configuration-") and name.endswith(".txt"))
        self.assertIn("[rocketpool]\nalertmanager.discordWebhookURL = <set>\nroot.executionClient = nethermind",
                      content)
        self.assertIn("[machine]", content)
        self.assertNotIn("S7XX", configuration_text(self.mon.store, self.cfg))   # no serial numbers

    def test_email_with_attachment(self):
        import smtplib
        from node_monitor.config import EmailConfig
        from node_monitor.notify import Notifier
        sent = []

        class FakeSMTP:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self):
                pass

            def login(self, *a):
                pass

            def send_message(self, msg):
                sent.append(msg)
        original = smtplib.SMTP
        smtplib.SMTP = FakeSMTP
        try:
            self.cfg.email = EmailConfig(enabled=True, smtp_server="x", sender="a@b", recipients=["c@d"])
            Notifier(self.cfg).send("report", "Daily", "text", "<p>html</p>", is_report=True,
                                    attachments=[("configuration-2026-12-18.txt", "a = 1\n")])
        finally:
            smtplib.SMTP = original
        msg = sent[0]
        self.assertEqual(msg.get_content_type(), "multipart/mixed")
        files = [p.get_filename() for p in msg.walk() if p.get_filename()]
        self.assertEqual(files, ["configuration-2026-12-18.txt"])
        types = [p.get_content_type() for p in msg.walk()]
        self.assertIn("text/html", types)

    def test_split(self):
        text = "\n".join("line %d" % i for i in range(1000))
        chunks = _split(text, 1900)
        self.assertTrue(all(len(c) < 1900 for c in chunks))
        self.assertEqual("\n".join(chunks), text)


if __name__ == "__main__":
    unittest.main()
