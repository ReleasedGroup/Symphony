#!/usr/bin/env bash
# Install the digest-matched worker and its fixed NuGet.org transport on the Docker VM.
set -euo pipefail
umask 077
bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
worker=/usr/local/lib/symphony-docs/workspace_broker.py
previous=/var/lib/symphony-marketplace/workspace-broker-before-sdk.py
units=/etc/systemd/system
override=$units/symphony-workspace@.service.d/nuget-check.conf
legacy=fb89ec3ca669662890b43b8bd2835d96332298390641c2ed577bafd1b8d098f3
replace_worker() {
  install -m 0644 -- "$1" "$worker.new"
  mv -fT -- "$worker.new" "$worker"
}
check_worker() {
  if [[ -f $worker ]] && ! cmp -s -- "$worker" "$bundle/workspace_broker.py"; then
    local installed
    installed=$(sha256sum "$worker" | cut -d' ' -f1)
    [[ $installed == "$legacy" || $installed == "${SYMPHONY_PREVIOUS_WORKSPACE_BROKER_SHA256:-}" ]] ||
      { echo 'The installed workspace broker has local changes. Inspect it before upgrading.' >&2; exit 1; }
  fi
}
case ${1:-} in
  check)
    check_worker
    ;;
  install)
    check_worker
    if [[ -f $worker ]] && ! cmp -s -- "$worker" "$bundle/workspace_broker.py"; then
      install -m 0600 -- "$worker" "$previous"
    fi
    install -d -m 0755 -- "$(dirname -- "$override")"
    cat > "$override" <<'UNIT'
[Service]
RuntimeMaxSec=950
UNIT
    cat > "$units/symphony-nuget.socket" <<'UNIT'
[Unit]
Description=Private transport for Symphony NuGet restores
[Socket]
ListenStream=/run/symphony-nuget/feed.sock
DirectoryMode=0700
SocketMode=0666
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
UNIT
    cat > "$units/symphony-nuget.service" <<'UNIT'
[Unit]
Description=Forward Symphony package restores to NuGet.org
[Service]
ExecStart=/lib/systemd/systemd-socket-proxyd --exit-idle-time=60s api.nuget.org:443
DynamicUser=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UNIT
    chmod 0644 "$override" "$units/symphony-nuget."{service,socket}
    systemctl daemon-reload
    systemctl enable --now symphony-nuget.socket
    replace_worker "$bundle/workspace_broker.py"
    ;;
  rollback)
    [[ -f $previous ]] || exit 0
    [[ $(sha256sum "$previous" | cut -d' ' -f1) == "$legacy" ]] ||
      { echo 'The saved workspace broker differs from the previous release.' >&2; exit 1; }
    cmp -s -- "$worker" "$bundle/workspace_broker.py" || cmp -s -- "$worker" "$previous" ||
      { echo 'The workspace broker changed after installation.' >&2; exit 1; }
    replace_worker "$previous"
    systemctl disable --now symphony-nuget.socket
    systemctl stop symphony-nuget.service
    rm -f -- "$override" "$units/symphony-nuget."{service,socket}
    systemctl daemon-reload
    ;;
  *) echo 'Use workspace-checks.sh install or rollback.' >&2; exit 2 ;;
esac
