import importlib.util
import os
import tempfile
import unittest

from node_monitor.hosts import inventory, parse_metrics

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("collect_config",
                                              os.path.join(HERE, "..", "scripts", "collect_config.py"))
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

SETTINGS = """\
root:
  version: v1.15.4
  network: mainnet
  executionClientMode: local
  executionClient: nethermind
  bnMetricsPort: "9100"
  consensusClient: nimbus
  checkpointSyncProvider: https://user:hunter2@sync.example.org
mevBoost:
  enableRegulatedAllMev: "true"
  relays:
    - flashbots
    - ultrasound
alertmanager:
  discordWebhookURL: https://discord.com/api/webhooks/123/abc
  enableAlerting: "true"
nethermind:
  pruneMemSize: "1024"
  additionalFlags: --Sync.AncientReceiptsBarrier=18470089  # comment
bitfly:
  apiKey: ""
  machineName: "my machine"
"""


class CollectConfigTest(unittest.TestCase):
    def test_parse_and_redact(self):
        flat = cc.parse_yaml(SETTINGS)
        self.assertEqual(flat["root.executionClient"], "nethermind")
        self.assertEqual(flat["root.bnMetricsPort"], "9100")
        self.assertEqual(flat["mevBoost.relays"], "flashbots, ultrasound")
        self.assertEqual(flat["nethermind.additionalFlags"], "--Sync.AncientReceiptsBarrier=18470089")
        self.assertEqual(flat["bitfly.machineName"], "my machine")
        self.assertEqual(cc.redact("alertmanager.discordWebhookURL", flat["alertmanager.discordWebhookURL"]), "<set>")
        self.assertEqual(cc.redact("bitfly.apiKey", ""), "<empty>")
        self.assertEqual(cc.redact("geth.containerTag", "ethereum/client-go:v1.17.11@sha256:" + "7" * 64),
                         "ethereum/client-go:v1.17.11")
        self.assertEqual(cc.redact("root.checkpointSyncProvider", flat["root.checkpointSyncProvider"]),
                         "https://<credentials>@sync.example.org")

    def test_metrics_round_trip(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, ".rocketpool2"))
        with open(os.path.join(home, ".rocketpool2", "user-settings.yml"), "w") as f:
            f.write(SETTINGS)
        text = cc.collect([home], [])
        self.assertNotIn("hunter2", text)
        self.assertNotIn("webhooks/123", text)
        inv = inventory(parse_metrics(text))
        self.assertEqual(inv["config rocketpool2:root.consensusClient"], "nimbus")
        self.assertEqual(inv["config rocketpool2:alertmanager.discordWebhookURL"], "<set>")


if __name__ == "__main__":
    unittest.main()
