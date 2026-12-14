#!/usr/bin/env bash
# Show what the staking-node-monitor setup has on this machine, and what looks wrong.
# Run on every machine (hypervisor, containers, physical nodes):
#   sudo bash /opt/staking-node-monitor/scripts/check_setup.sh
# Reads only; changes nothing.

TEXTFILE=/var/lib/prometheus/node-exporter
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
warn() { printf '  \033[33mCHECK\033[0m %s\n' "$*"; }
info() { printf '  %s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }
metrics() { curl -s --max-time 5 "http://localhost:$1/metrics" 2>/dev/null; }

[ "$(id -u)" -eq 0 ] || echo "(run with sudo for complete results)"

echo "== Machine"
virt=$(systemd-detect-virt 2>/dev/null); virt=${virt:-none}
. /etc/os-release 2>/dev/null
info "$(hostname) · ${PRETTY_NAME:-unknown OS} · kernel $(uname -r) · virtualisation: $virt"
case "$virt" in
  lxc|lxc-libvirt|openvz) container=1; info "container: drive health and temperatures belong to the host" ;;
  *) container=0 ;;
esac
if have timedatectl; then
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && ok "clock synchronised" \
    || { [ $container = 1 ] && info "clock: set by the host" || warn "clock not synchronised (NTP)"; }
fi

echo "== Listening ports (clients, exporters)"
ss -ltnpH 2>/dev/null | awk '{print $4, $6}' | grep -E ':(5052|8545|9100|9101|9103) ' \
  | sed -E 's/users:\(\("([^"]+)".*/\1/' | sort -u | sed 's/^/  /' || true

echo "== node_exporter"
exporter_port=""
if dpkg-query -W -f='${Status}' prometheus-node-exporter 2>/dev/null | grep -q "ok installed"; then
  ver=$(dpkg-query -W -f='${Version}' prometheus-node-exporter)
  args=$(grep -E '^ARGS=' /etc/default/prometheus-node-exporter 2>/dev/null)
  port=$(echo "$args" | grep -oE 'listen-address=[^ "]*:[0-9]+' | grep -oE '[0-9]+$'); port=${port:-9100}
  systemctl is-active --quiet prometheus-node-exporter && ok "Debian package $ver, port $port ${args:+($args)}" \
    || warn "Debian package $ver installed but not running"
  exporter_port=$port
else
  info "Debian package not installed"
fi
if have docker; then
  docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | grep -iE 'exporter|prometheus|grafana' \
    | sed 's/^/  docker: /'
fi

echo "== Drive health collectors"
for t in smartmon nvme; do
  unit=prometheus-node-exporter-$t.timer
  if systemctl cat "$unit" >/dev/null 2>&1; then
    state=$(systemctl is-active "$unit")
    if [ $container = 1 ]; then
      [ "$state" = active ] && warn "$unit active in a container: disable it (sudo systemctl disable --now $unit)" \
        || ok "$unit off (container)"
    elif [ "$t" = smartmon ] && ! ls /dev/sd* /dev/hd* >/dev/null 2>&1; then
      ok "$unit not needed (no SATA/IDE drive; NVMe drives are covered by the nvme collector)"
    else
      [ "$state" = active ] && ok "$unit active" || warn "$unit inactive: sudo systemctl enable --now $unit"
    fi
  fi
done
if [ $container = 0 ]; then
  have smartctl && ok "smartmontools installed" || warn "smartmontools missing: sudo apt install smartmontools"
  have nvme && ok "nvme-cli installed" || info "nvme-cli not installed (only needed for NVMe drives)"
fi
if [ -n "$exporter_port" ]; then
  m=$(metrics "$exporter_port")
  n_nvme=$(echo "$m" | grep -c '^nvme_percentage_used_ratio')
  n_smart=$(echo "$m" | grep -c '^smartmon_device_smart_healthy')
  n_temp=$(echo "$m" | grep -c '^node_hwmon_temp_celsius')
  info "published on port $exporter_port: $n_temp temperature sensor(s), $n_nvme NVMe wear value(s), $n_smart SMART status(es)"
  if [ $container = 0 ] && [ "$n_nvme" = 0 ] && [ "$n_smart" = 0 ]; then
    warn "no drive health metrics: start the collectors or check their logs (journalctl -u 'prometheus-node-exporter-*')"
  fi
fi

echo "== Client configuration collector"
homes=$(ls -d /home/*/.rocketpool* /home/*/.hyperdrive* /root/.rocketpool* /root/.hyperdrive* 2>/dev/null)
if [ -n "$homes" ]; then
  info "staking stacks found: $(echo $homes | tr '\n' ' ')"
  if [ -f /etc/cron.d/staking-config ]; then
    ok "cron job present: $(grep -v '^#' /etc/cron.d/staking-config | head -1)"
    f=$TEXTFILE/staking_config.prom
    if [ -f "$f" ]; then
      age=$(( $(date +%s) - $(stat -c %Y "$f") ))
      n=$(grep -c '^staking_config_info' "$f")
      [ $age -lt 1800 ] && ok "$f updated ${age}s ago, $n settings" || warn "$f is ${age}s old: is cron running?"
      [ -n "$exporter_port" ] && { metrics "$exporter_port" | grep -q '^staking_config_info' \
        && ok "published by node_exporter on port $exporter_port" \
        || warn "not published by the exporter on port $exporter_port (textfile folder?)"; }
    else
      warn "$f missing: run sudo python3 /opt/staking-node-monitor/scripts/collect_config.py"
    fi
  else
    warn "no /etc/cron.d/staking-config: see README, 'Client configuration'"
  fi
else
  info "no Rocket Pool / Hyperdrive settings here (nothing to collect)"
fi

echo "== Monitor"
if systemctl cat node-monitor >/dev/null 2>&1; then
  systemctl is-active --quiet node-monitor && ok "node-monitor service running" || warn "node-monitor service not running"
  [ -d /opt/staking-node-monitor/.git ] && info "code: $(git -C /opt/staking-node-monitor log -1 --format='%h %cs %s' 2>/dev/null)"
else
  info "node-monitor not installed here (only needed on one machine)"
fi
old=$(systemctl list-unit-files 2>/dev/null | grep -i 'rocketpool-monitor' ; \
      find /home /root /opt -maxdepth 3 -name rocketpool_monitor.py 2>/dev/null)
[ -n "$old" ] && warn "old v1 monitor still present: $old" || ok "no old v1 monitor"

echo "== Firewall"
if have ufw && ufw status 2>/dev/null | grep -q active; then
  ufw status 2>/dev/null | grep -E '5052|8545|9100|9101|9103' | sed 's/^/  /'
  info "remember: ports published by Docker bypass ufw"
elif have pve-firewall; then
  info "Proxmox firewall: $(pve-firewall status 2>/dev/null)"
else
  info "no ufw firewall active"
fi
