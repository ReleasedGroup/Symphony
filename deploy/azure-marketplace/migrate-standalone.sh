#!/usr/bin/env bash
# Run from a trusted release checkout on a drained, stopped Marketplace VM.
set -euo pipefail
umask 077
fail() { echo "$*" >&2; exit 1; }

verify_image() (
  local image=$1 bootstrap=$2
  [[ $image =~ ^[a-z0-9]+([.:-][a-z0-9]+)+(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[a-f0-9]{64}$ ]] ||
    fail 'Supply the digest-pinned Symphony image from the matching release.'
  docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image" >/dev/null
  tmp=$(mktemp -d)
  container=''
  trap 'if [[ -n $container ]]; then docker rm -v "$container" >/dev/null; fi; rm -rf -- "$tmp"' EXIT
  container=$(docker create --network none --read-only --cap-drop ALL "$image")
  docker cp "$container:/opt/symphony/marketplace-host/." "$tmp/"
  [[ -z $(find "$tmp" ! -type f ! -type d -print -quit) ]] || fail 'Unexpected file type in image host programs.'
  cmp -s "$tmp/bootstrap.sh" "$bootstrap" || fail 'The selected engine and reviewed host launcher must come from the same release.'
  for file in docs_intake.py docs_draft_broker.py docs_service.py docs_isolation.py workspace_broker.py workspace_context.py github_publication.py markdown_drafts.py tool-catalog.json; do
    cmp -s "$tmp/$file" "/usr/local/lib/symphony-docs/$file" || fail "Host helper $file also needs an upgrade. Use a fresh installation."
  done
)

migrate_files() (
  local action=$1 config_dir=$2 launcher=$3 bootstrap=$4 image=${5:-}
  cd "$config_dir"
  exec 9>dispatch-maintenance.lock
  flock -n 9 || fail 'Another dispatch migration is in progress.'
  backup=dispatch-before-standalone
  tmp=$(mktemp -d .dispatch-migration.XXXXXX)
  staged_launcher=$(mktemp "${launcher}.XXXXXX")
  trap 'rm -rf -- "$tmp"; rm -f -- "$staged_launcher"' EXIT
  hash() { sha256sum -- "$1" | cut -d' ' -f1; }
  # v0.1.23 and this update share the same worker sockets, host helpers and database schema.
  legacy=e49f35bc4e5dc15ffecbdf94f3450e46bd822c5ce235695f42b68c9bc2d29b40
  compatible=01b105b58a9d44f443f2710ba542c225f3759f392a23b07b67fa50afa5ef956a
  current=$(hash "$launcher")
  if [[ $action == apply ]]; then
    awk '$0 == "cat > /usr/local/sbin/symphony-marketplace-start <<\047RUN\047" {copy=1; next}
         copy && $0 == "RUN" {exit}
         copy {print}' "$bootstrap" > "$tmp/launcher"
    grep -Fq 'ManagedLease__Enabled=false' "$tmp/launcher" || fail 'This release lacks standalone dispatch.'
    updated=$(hash "$tmp/launcher")
  fi
  if [[ ! -d $backup ]]; then
    [[ $action == apply ]] || fail 'No saved managed installation to restore.'
    [[ $current == "$updated" || ( $current == "$legacy" && $updated == "$compatible" ) ]] ||
      fail 'The installed launcher and release are incompatible. Use the matching release or a fresh installation.'
    if jq -e '.dispatchMode == "standalone"' config.json >/dev/null; then
      [[ $current == "$updated" ]] || fail 'Standalone configuration has a different launcher.'
      [[ -z $image || $image == "$(jq -er .symphonyImage config.json)" ]] || fail 'Use the release upgrade procedure to replace an existing standalone image.'
      echo 'Standalone configuration is already installed.'
      exit 0
    fi
    jq -e '((has("dispatchMode")|not) or .dispatchMode == "managed") and
           (.leaseSecret | type == "string" and length > 0)' config.json >/dev/null ||
      fail 'Expected a managed Marketplace installation.'
    mkdir "$tmp/saved"
    cp -- config.json "$tmp/saved/config.json"
    cp -- "$launcher" "$tmp/saved/launcher"
    jq --arg image "$image" '.dispatchMode = "standalone" | .leaseSecret = "" |
       .githubPublicationMode //= "vm" | if $image != "" then .symphonyImage = $image else . end' \
       config.json > "$tmp/saved/standalone.json"
    printf '%s\n' "$updated" > "$tmp/saved/standalone.sha256"
    mv -T -- "$tmp/saved" "$backup"
  fi

  cp -- "$backup/standalone.json" "$tmp/config.json"
  cmp -s config.json "$backup/config.json" || cmp -s config.json "$tmp/config.json" ||
    fail 'Installation settings have changed since the backup. Inspect them before continuing.'
  saved=$(hash "$backup/launcher")
  expected=$(cat "$backup/standalone.sha256")
  [[ $current == "$saved" || $current == "$expected" ]] || fail 'The installed launcher changed since the backup.'
  if [[ $action == rollback ]]; then
    cp -- "$backup/config.json" "$tmp/config.json"
    mv -fT -- "$tmp/config.json" config.json
    install -m 0700 "$backup/launcher" "$staged_launcher"
    mv -fT -- "$staged_launcher" "$launcher"
    echo 'Restored the saved managed configuration. Start Symphony to apply it.'
  else
    [[ $updated == "$expected" ]] || fail 'Use the same release checkout that created this migration backup.'
    [[ -z $image || $image == "$(jq -er .symphonyImage "$tmp/config.json")" ]] || fail 'The image differs from the saved migration.'
    # A new launcher reading the old record still waits for signed renewals.
    install -m 0700 "$tmp/launcher" "$staged_launcher"
    mv -fT -- "$staged_launcher" "$launcher"
    mv -fT -- "$tmp/config.json" config.json
    echo 'Standalone configuration installed. Start Symphony and resume when ready.'
  fi
)

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  [[ ( $# == 1 || $# == 2 ) && $1 == apply || $# == 1 && $1 == rollback ]] ||
    fail 'Usage: migrate-standalone.sh apply [release-image@sha256:digest] | rollback'
  (( EUID == 0 )) || fail 'Run as the Marketplace VM administrator.'
  bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
  state=$(systemctl show -p ActiveState --value symphony-marketplace.service)
  [[ $state == inactive || $state == failed ]] || fail 'Drain Symphony and stop symphony-marketplace.service before changing dispatch.'
  running=$(docker ps --filter 'name=^/symphony-mp-engine$' --format '{{.Names}}')
  [[ -z $running ]] || fail 'The engine is still running. Drain and stop it before changing dispatch.'
  image=${2:-}
  if [[ $1 == apply ]]; then
    [[ -n $image ]] || image=$(jq -er .symphonyImage /etc/symphony-marketplace/config.json)
    verify_image "$image" "$bundle/bootstrap.sh"
  fi
  migrate_files "$1" /etc/symphony-marketplace /usr/local/sbin/symphony-marketplace-start "$bundle/bootstrap.sh" "$image"
  # A deliberate start of the new or restored version gets a fresh startup allowance.
  systemctl reset-failed symphony-marketplace.service
fi
