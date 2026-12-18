# Staking node monitor

Email and Discord alerts, plus daily 24h / 7d / 30d reports, for Ethereum staking setups
(Rocket Pool Smartnode, NodeSet Hyperdrive or any client stack). It reads the standard
**Beacon API** and **execution JSON-RPC** directly, so it works with every client and with
split setups (execution/consensus on one machine, validator clients on others).

It answers three questions:

1. **Are my clients healthy?** Every minute, for every execution + consensus pair.
2. **Are my machines healthy?** Every minute: disk space, disk I/O, CPU, iowait, memory,
   swap, load, clock sync, reboots.
3. **Are my validators doing their duties?** Every epoch, for every validator you run.

## What it checks

| Target | How | Alert when |
|---|---|---|
| Consensus client | `/eth/v1/node/syncing`, `/peer_count`, `/version` | API unreachable, syncing, head lagging behind the wall clock, optimistic mode, execution client offline, low peers |
| Execution client | `eth_syncing`, latest block, `net_peerCount`, `web3_clientVersion` | RPC unreachable, syncing, latest block too old, low peers |
| All pairs at once | — | **critical** when no healthy consensus (or execution) client is left |
| Missed attestations | `/eth/v1/beacon/rewards/attestations/{epoch}` | a validator misses N attestations in a row (default 1: alert at the first miss; 2 or more ignores isolated misses, which then only show in the daily report). A miss means the attestation was not included in time, as on beaconcha.in. The alert gives the offline/online counts and lists the offline validators; while it lasts, a message follows for each epoch where more validators go offline; the recovery message, once every validator has attested again (`clean_epochs_to_resolve`), gives the full total and its cost |
| Effectiveness | `/eth/v1/beacon/rewards/attestations/{epoch}` | used in reports (actual vs ideal head/target/source rewards) |
| Upcoming duties | proposer duties, sync committee duties | info when a block proposal is assigned (with its expected time) and when a validator is selected for a sync committee (with start and end times) |
| Block proposals | proposer duties + block headers | **critical** on a missed proposal; info on success with the **reward earned** |
| Machine resources | Prometheus `node_exporter` `/metrics` | disk almost full (**critical** above 95%), high iowait or disk I/O, memory or swap pressure, high load, CPU or SSD too hot, clock not synchronised or drifting, exporter unreachable; info on reboot |
| Validator status | `/eth/v1/beacon/states/head/validators` | activation, exit, withdrawal (info), slashing (**critical**) |

Every alert includes the measured values and the state of all client pairs at that moment,
and machines at that moment, so you can tell at once whether a missed attestation comes
from a client, a validator client or an overloaded machine. When an incident ends you get a recovery message with its duration.

Noise control: a client must fail several checks in a row before an alert (default 2),
a machine resource 5 checks (about 5 minutes), `missed_epochs_before_alert` can require
several missed attestations in a row before a validator counts as offline. Critical alerts are repeated every few hours while they last (default 6 h).

### Catch-up after a stop

When the monitor restarts after a stop (reboot, crash, power cut), it reads the epochs it
missed back from the chain, up to `backfill_max_hours` (24 h), a few epochs per check:
missed attestations, attestation rewards and blocks proposed (with their rewards) are added to
the statistics at their real time, and **one summary message** tells you what happened:
`Catch-up after 3 h 10 min: 42 missed attestation(s), 1 block(s) proposed`. Client health and
machine resources are live measurements and cannot be recovered; missed proposals are only
found if the beacon node still serves the proposer duties of past epochs.

### Block rewards

For each block proposed, the success message gives the consensus reward
(`/eth/v1/beacon/rewards/blocks`) and the execution reward:

- **MEV-boost blocks**: the builder's payment to your fee recipient (the last transaction
  of the block, sent by the builder).
- **Locally built blocks**: the priority fees, from the block receipts
  (`eth_getBlockReceipts`, supported by all major execution clients).

Block rewards are also totalled in the daily report.

### Privacy and external services

All data comes from your own clients (beacon API, execution JSON-RPC, node_exporter). The
monitor never queries a third-party API. `explorer_url` (beaconcha.in by default) is only
used to build clickable links in messages; leave it empty to send no links. The only
outgoing connections are your SMTP server, your Discord webhook and the optional heartbeat.

### History and journal

Per-minute samples are kept 90 days (`retention_days`), then replaced by **hourly
aggregates kept forever** (average, 95th percentile, min, max). Epochs, block proposals,
incidents, disk usage, disk health and the journal are never deleted: about 15 MB a year.

The **journal** records what changes, automatically:

- client versions (`Nimbus v26.10.2 → v26.12.0`, with an info message);
- machine inventory from node_exporter: OS, kernel, hardware, BIOS, CPUs, memory,
  filesystems, network link speed, drive models and firmware (serial numbers are never kept);
- client configuration, from the optional collector script (see below);
- reboots, validator status changes, new disk media errors;
- your own **notes**, for what nothing else can see:

  ```bash
  python3 -m node_monitor -c config.ini --note "Cleaned fan and heatsink" --host node-b
  python3 -m node_monitor -c config.ini --note "Moved to the cellar" --host node-b --at "2026-12-14 10:30"
  python3 -m node_monitor -c config.ini --journal 30     # print the last 30 days
  ```

The daily report shows each machine's inventory, its containers and their versions, and the
journal of the last 7 days; the full configuration of every machine (all settings, secrets
masked) is attached as `configuration-YYYY-MM-DD.txt` (`attach_configuration`).

## Daily report

Sent by email (HTML + plain text) and/or Discord at a fixed time (`daily_report_time`, in
the `timezone` you choose: UTC, the server's local time, or a zone name). Values above an
alert threshold are shown in **bold red** in the email and marked ⚠ in plain text. Alert types
listed in `report_only_alerts` (for example memory and temperatures) are never sent as messages
but still appear in the report.

- **Clients**: availability, incident count, total and longest downtime, average peers,
  95th percentile head lag, current client version.
- **Machines**: CPU and iowait (average / 95th percentile), disk I/O, peak memory and swap,
  peak CPU and disk temperatures, clock offset, and for each filesystem the usage, growth per day over 7 days and an
  estimate of **days until full** (execution client databases keep growing).
- **Validators** (per group): active / pending / exited counts, attestation rate, missed
  attestations, effectiveness, attestation rewards, blocks proposed / missed, block rewards.
- Each metric for **24h, 7d and 30d**, with a trend arrow (24h compared with 7d).
- All incidents of the last 24 hours.
- Monitor coverage, so you can see whether the monitor itself was down.

See an example: [`docs/example-report.txt`](docs/example-report.txt) (plain text, as sent to
Discord) or [`docs/example-report.html`](docs/example-report.html) (as sent by email). It uses
generic names and synthetic figures, generated by `scripts/make_example_report.py` with the
real report code: run it again after changing the report format.

## Validator discovery

Keys are found automatically every 6 hours, so new validators are picked up and exited ones
drop out of attestation checks without any config change. Sources per group:

- `keys_dir`: a local directory scanned recursively. Public keys are read from keystore
  file/directory names and from the plaintext `pubkey` field of EIP-2335 keystores
  (Lighthouse, Teku, Nimbus and Lodestar layouts).
- `keys_command`: any command whose output contains the public keys, e.g. over SSH for keys
  on another machine.
- `keys_file`: a text file listing public keys and/or validator indices, one per line.
- `keys` / `indices`: public keys or validator indices written directly in the config,
  one per line and/or separated by commas:

  ```ini
  [validators:watched]
  keys =
  0xa1b2...
  0xc3d4...,
  indices = 123456, 234567
  ```

Manual keys and indices avoid giving the monitor SSH access to another machine, and let you
follow validators that you do not run (a friend's, a pool's). Sources can be combined.

Prysm stores keys in an encrypted wallet, so use `keys_command` or `keys_file` with Prysm.
Run `--once` after setup to check what was found.

## Installation

### 1. node_exporter on each machine

[node_exporter](https://github.com/prometheus/node_exporter) is the standard Prometheus agent
that publishes a machine's CPU, memory, disk, network and clock metrics at
`http://<machine>:9100/metrics`. The monitor reads that page directly: no Prometheus server
or Grafana needed. Install it on **every machine** you want to watch, including the one
running the monitor:

```bash
sudo apt install prometheus-node-exporter     # Debian / Ubuntu; starts as a systemd service
curl -s http://localhost:9100/metrics | grep '^node_load1'   # check that it answers
```

Port 9100 listens on all interfaces. Allow only the machine running the monitor, e.g. with ufw:

```bash
sudo ufw allow from <monitor-ip> to any port 9100 proto tcp
```

Notes:

- If Rocket Pool or Hyperdrive metrics are enabled, a node_exporter may already be running
  in Docker: check its port in the service configuration and use that one instead.
- **LXC containers** (e.g. on Proxmox) cannot read the physical drives, and report the host's
  temperature sensors. Install node_exporter and the drive health collectors on the
  hypervisor too, add it as a `[host:...]`, and mark each container with
  `container_of = <host name>`: its temperatures and drive health are then left to the host
  (reported and alerted once), while its CPU, memory, filesystems and configuration are still
  monitored.
- Then add one `[host:NAME]` section per machine in `config.ini`.

**Temperatures.** CPU (Intel `coretemp`, AMD `k10temp`) and NVMe SSD temperatures are
published by node_exporter out of the box. For SATA SSDs and hard drives, either:

- load the kernel's `drivetemp` module (simplest):

  ```bash
  sudo modprobe drivetemp
  echo drivetemp | sudo tee /etc/modules-load.d/drivetemp.conf   # keep it after reboot
  ```

- or use the SMART collector shipped with Debian/Ubuntu's `prometheus-node-exporter-collectors`:

  ```bash
  sudo apt install smartmontools
  sudo systemctl enable --now prometheus-node-exporter-smartmon.timer
  ```

Virtual machines and containers usually see no temperature sensors: monitor the physical
host for those. Check what a machine reports with
`curl -s http://localhost:9100/metrics | grep -E 'hwmon_temp|smartmon_temperature'`.

**Drive health (optional, recommended).** Wear, spare blocks, media errors, hours and data
written come from the SMART and NVMe collectors shipped with Debian/Ubuntu's
`prometheus-node-exporter-collectors`:

```bash
sudo apt install smartmontools nvme-cli
systemctl list-timers 'prometheus-node-exporter-*'          # see which collectors exist
sudo systemctl enable --now prometheus-node-exporter-smartmon.timer prometheus-node-exporter-nvme.timer
curl -s http://localhost:9100/metrics | grep -E '^(nvme_percentage_used|smartmon_device_smart_healthy)'
```

**Client configuration (optional).** `scripts/collect_config.py` publishes the Rocket Pool
Smartnode and Hyperdrive settings (`~/.rocketpool*/user-settings.yml`,
`~/.hyperdrive*/user-settings.yml`) and the running containers' images through
node_exporter's textfile collector. The monitor then journals every change (client switched,
pruning or MEV settings, image upgraded…). Secrets (passwords, API keys, tokens, webhooks,
keys, credentials in URLs) are never written out. On each machine:

```bash
sudo git clone https://github.com/willyfully/staking-node-monitor /opt/staking-node-monitor
sudo python3 /opt/staking-node-monitor/scripts/collect_config.py --print | less   # check what is published
echo '*/15 * * * * root /usr/bin/python3 /opt/staking-node-monitor/scripts/collect_config.py' \
  | sudo tee /etc/cron.d/staking-config
```

The script writes to `/var/lib/prometheus/node-exporter/` (Debian's textfile folder); use
`--out` for another folder. A node_exporter running in Docker usually does not read that
folder: install Debian's package next to it on another port
(`ARGS="--web.listen-address=:9101"` in `/etc/default/prometheus-node-exporter`) and point
the monitor at that one.

### 2. The monitor

On the machine that will run it (for example the validator client machine):

```bash
sudo git clone https://github.com/willyfully/staking-node-monitor /opt/staking-node-monitor
sudo chown -R $USER: /opt/staking-node-monitor   # the user that will run the service
cd /opt/staking-node-monitor
sudo apt install python3-requests      # or: pip install -r requirements.txt
cp config.example.ini config.ini && chmod 600 config.ini
nano config.ini

python3 -m node_monitor -c config.ini --once         # dry run: clients, machines, validators found
python3 -m node_monitor -c config.ini --test-notify  # test email / Discord
python3 -m node_monitor -c config.ini --report-now   # send a report now
```

### 3. Run it as a service

Edit `User` and paths in `node-monitor.service` first, then:

```bash
sudo mkdir -p /var/lib/node-monitor && sudo chown $USER: /var/lib/node-monitor
sudo cp node-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now node-monitor
journalctl -u node-monitor -f
```

The service sends a message when it starts and when it stops. To be warned if the machine
running the monitor dies, set `heartbeat_url` to a dead man's switch such as
[healthchecks.io](https://healthchecks.io).

### Network access

The monitor needs the beacon API (default port 5052) and the execution JSON-RPC (default
8545) of each client pair, and node_exporter (9100) on each machine. With Rocket Pool or Hyperdrive, enable the option that exposes
these ports in the service configuration. Then allow only the monitor's machine in your
firewall. **Never expose these ports to the internet.**

## Example setup

One machine runs the main execution + consensus pair, one runs the Rocket Pool validator
clients (rp1, rp2, rp3), and a third runs Hyperdrive with its own client pair, used by
everything as fallback. The monitor runs on the validator machine: see
[`config.example.ini`](config.example.ini).

## Development

```bash
python3 -m unittest -v
```

Tests run against a small fake beacon node / execution client (`tests/fake_node.py`).

## Resilience

The monitor runs at home, next to the nodes. Three things can go wrong, each with its answer:

1. **The monitor or its machine stops**: nothing tells you, since the monitor is what would.
   Set `heartbeat_url` to a dead man's switch such as [healthchecks.io](https://healthchecks.io)
   (free): the monitor pings it every minute, and the service emails you when the pings stop.
2. **Power or internet cut at home**: nodes and monitor go down together, and nothing at home
   can warn you. Only an outside service can: the heartbeat above, and validator alerts from an
   explorer such as beaconcha.in (notifications for offline validators), which watch the chain,
   not your machines.
3. **The monitor's machine or disk dies**: the history is lost. Set `backup_dir`: after each
   daily report the monitor writes a consistent copy of its database
   (`monitor-YYYY-MM-DD.db`, `backup_keep` copies). Put that folder on, or copy it to,
   **another machine**, for example from the machine that receives the copies:

   ```bash
   # crontab on the other machine: fetch the backups every night
   30 7 * * * rsync -a --delete user@monitor-host:/var/lib/node-monitor/backups/ ~/node-monitor-backups/
   ```

   Back up `config.ini` once too, somewhere private: it holds your SMTP password and webhook.

   One-off backup: `python3 -m node_monitor -c config.ini --backup [/folder]`.
   **Restore**: install the monitor on any machine, copy `config.ini`, then
   `cp monitor-YYYY-MM-DD.db /var/lib/node-monitor/monitor.db` and start the service: the
   history, open incidents and journal carry on.

## Checking a machine

```bash
sudo bash /opt/staking-node-monitor/scripts/check_setup.sh
```

Read-only: shows, for the machine it runs on, the exporters and their ports, the drive
health collectors (and whether they belong there: not in a container), the configuration
collector and its last run, the monitor service, any leftover v1 monitor, and firewall rules.

## Updating

```bash
cd /opt/staking-node-monitor && git pull
python3 -m node_monitor -c config.ini --check-config   # new and obsolete options
sudo systemctl restart node-monitor
```

New options have defaults, so an old `config.ini` keeps working; `--check-config` lists them
(and options that are no longer used) so you can copy what you want to change from
`config.example.ini`. The database is upgraded automatically.

## Upgrading from v1

v1 parsed the output of `rocketpool node sync` / `hyperdrive service sync`. v2 uses the
APIs directly and has a new configuration format: start again from `config.example.ini`.
`send_stop_notification.py` is replaced by `--notify-stop`.

## License

MIT
