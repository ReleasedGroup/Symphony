#!/usr/bin/env bash
# Install the local timer from a digest-verified host bundle.
set -euo pipefail
umask 077
mode=${1:?bootstrap or enroll}
channel=${2:-manual}
start=${3:-02:00}
minutes=${4:-120}
[[ $EUID == 0 && ( $mode == bootstrap || $mode == enroll ) ]]
[[ $channel == manual || $channel == latest || $channel == patch ]]
[[ $start =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ && $minutes =~ ^(60|120|240|360)$ ]]
state=/var/lib/symphony-marketplace/updates
program=/usr/local/lib/symphony-updates
bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
install -d -m 0755 "$program" "$state/public"
install -d -m 0700 "$state/private"
# After first start the engine owns its preference directory. Preserve that ownership on re-enrollment.
[[ -d $state/preferences ]] || install -d -m 0700 "$state/preferences"
for file in marketplace_update.py credential_rotation.py credential_vault.py update_feed.py update_host.py update_volume.py; do
  install -m 0644 "$bundle/$file" "$program/$file.new"
  mv -fT "$program/$file.new" "$program/$file"
done
if [[ $mode == enroll || ! -e "$state/preferences/policy.json" ]]; then
  # Write as root in the private directory before the atomic rename into engine-owned preferences.
  tmp=$(mktemp "$state/private/.policy.XXXXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  jq -n --arg channel "$channel" --arg start "$start" --argjson minutes "$minutes" \
    '{channel:$channel,startUtc:$start,durationMinutes:$minutes}' > "$tmp"
  chmod 0644 "$tmp"
  mv -fT "$tmp" "$state/preferences/policy.json"
fi
cat > /etc/systemd/system/symphony-updates.service <<'UNIT'
[Unit]
Description=Check and apply authenticated Symphony GitHub releases
After=docker.service network-online.target
Wants=docker.service network-online.target
[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 -EsB /usr/local/lib/symphony-updates/marketplace_update.py
TimeoutStartSec=90min
UNIT
cat > /etc/systemd/system/symphony-updates.timer <<'UNIT'
[Unit]
Description=Check the Symphony maintenance window and recover interrupted updates
[Timer]
OnBootSec=2min
OnUnitInactiveSec=1min
RandomizedDelaySec=15s
[Install]
WantedBy=timers.target
UNIT
chmod 0644 /etc/systemd/system/symphony-updates.{service,timer}
systemctl daemon-reload
if [[ -f /etc/systemd/system/symphony-credentials.socket || $(jq -er .symphonyImage /etc/symphony-marketplace/config.json) == ghcr.io/releasedgroup/symphony-marketplace@sha256:* ]]; then
  systemctl enable --now symphony-updates.timer
else
  systemctl disable --now symphony-updates.timer
fi
