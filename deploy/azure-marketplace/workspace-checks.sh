#!/usr/bin/env bash
# Install the digest-matched worker and the fixed dependency-registry transports.
set -euo pipefail
umask 077
bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
worker=/usr/local/lib/symphony-docs/workspace_broker.py
previous=/var/lib/symphony-marketplace/workspace-broker-before-sdk.py
units=/etc/systemd/system
override=$units/symphony-workspace@.service.d/nuget-check.conf
legacy=fb89ec3ca669662890b43b8bd2835d96332298390641c2ed577bafd1b8d098f3
sdk_worker=71d39d7ff169cb4f49e34dfe3d9d978ccf02181cc09fdcd4707f8d032ae4be20
browser_worker=0081af9a7bc595974d4c6bf12a963b0ac7c335d1d22e312216312816978028c1
replace_worker() {
  install -m 0644 -- "$1" "$worker.new"
  mv -fT -- "$worker.new" "$worker"
}
check_worker() {
  if [[ -f $worker ]] && ! cmp -s -- "$worker" "$bundle/workspace_broker.py"; then
    local installed
    installed=$(sha256sum "$worker" | cut -d' ' -f1)
    [[ $installed == "$legacy" || $installed == "$sdk_worker" || $installed == "$browser_worker" || $installed == "${SYMPHONY_PREVIOUS_WORKSPACE_BROKER_SHA256:-}" ]] ||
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
    install -d -m 0700 -- /etc/symphony-marketplace/registry
    install -d -m 0755 -- "$(dirname -- "$override")"
    cat > "$override" <<'UNIT'
[Service]
RuntimeMaxSec=950
Environment=DOCKER_CONFIG=/etc/symphony-marketplace/registry
Environment=DOCKER_HOST=unix:///var/run/docker.sock
LoadCredential=catalog:/var/lib/symphony-marketplace/tools/tool-catalog.json
UNIT
    for registry in nuget npm; do
      case $registry in nuget) host=api.nuget.org ;; npm) host=registry.npmjs.org ;; esac
      cat > "$units/symphony-$registry.socket" <<UNIT
[Unit]
Description=Private transport for Symphony $registry restores
[Socket]
ListenStream=/run/symphony-$registry/feed.sock
DirectoryMode=0700
SocketMode=0666
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
UNIT
      cat > "$units/symphony-$registry.service" <<UNIT
[Unit]
Description=Forward Symphony package restores to $host
[Service]
ExecStart=/lib/systemd/systemd-socket-proxyd --exit-idle-time=60s $host:443
DynamicUser=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UNIT
      chmod 0644 "$units/symphony-$registry."{service,socket}
    done
    chmod 0644 "$override"
    systemctl daemon-reload
    systemctl enable --now symphony-nuget.socket symphony-npm.socket
    install -m 0644 "$bundle/workspace_policy.py" "$(dirname -- "$worker")/workspace_policy.py"
    replace_worker "$bundle/workspace_broker.py"
    ;;
  rollback)
    [[ -f $previous ]] || exit 0
    saved=$(sha256sum "$previous" | cut -d' ' -f1)
    [[ $saved == "$legacy" || $saved == "$sdk_worker" || $saved == "$browser_worker" ]] ||
      { echo 'The saved workspace broker differs from the previous release.' >&2; exit 1; }
    cmp -s -- "$worker" "$bundle/workspace_broker.py" || cmp -s -- "$worker" "$previous" ||
      { echo 'The workspace broker changed after installation.' >&2; exit 1; }
    replace_worker "$previous"
    systemctl disable --now symphony-npm.socket
    systemctl stop symphony-npm.service
    rm -f -- "$units/symphony-npm."{service,socket}
    if [[ $saved == "$legacy" ]]; then
      systemctl disable --now symphony-nuget.socket
      systemctl stop symphony-nuget.service
      rm -f -- "$override" "$units/symphony-nuget."{service,socket}
    fi
    systemctl daemon-reload
    ;;
  *) echo 'Use workspace-checks.sh install or rollback.' >&2; exit 2 ;;
esac
