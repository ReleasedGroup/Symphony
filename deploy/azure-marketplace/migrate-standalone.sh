#!/usr/bin/env bash
# Run from a trusted release checkout on a drained, stopped Marketplace VM.
set -euo pipefail
umask 077
fail() { echo "$*" >&2; exit 1; }

migrate_files() (
  local action=$1 config_dir=$2 launcher=$3 bootstrap=$4
  cd "$config_dir"
  exec 9>dispatch-maintenance.lock
  flock -n 9 || fail 'Another dispatch migration is in progress.'
  backup=dispatch-before-standalone
  tmp=$(mktemp -d .dispatch-migration.XXXXXX)
  staged_launcher=$(mktemp "${launcher}.XXXXXX")
  trap 'rm -rf -- "$tmp"; rm -f -- "$staged_launcher"' EXIT
  hash() { sha256sum -- "$1" | cut -d' ' -f1; }
  # v0.1.23 and its dispatch-only host update share the same engine and worker interfaces.
  legacy=e49f35bc4e5dc15ffecbdf94f3450e46bd822c5ce235695f42b68c9bc2d29b40
  compatible=36e277dd0f3f8cc1d16825bf2446bd2326fc509901adb23170bcb578dba8e7a4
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
      echo 'Standalone configuration is already installed.'
      exit 0
    fi
    jq -e '((has("dispatchMode")|not) or .dispatchMode == "managed") and
           (.leaseSecret | type == "string" and length > 0)' config.json >/dev/null ||
      fail 'Expected a managed Marketplace installation.'
    mkdir "$tmp/saved"
    cp -- config.json "$tmp/saved/config.json"
    cp -- "$launcher" "$tmp/saved/launcher"
    printf '%s\n' "$updated" > "$tmp/saved/standalone.sha256"
    mv -T -- "$tmp/saved" "$backup"
  fi

  jq '.dispatchMode = "standalone" | .leaseSecret = ""' "$backup/config.json" > "$tmp/config.json"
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
    # A new launcher reading the old record still waits for signed renewals.
    install -m 0700 "$tmp/launcher" "$staged_launcher"
    mv -fT -- "$staged_launcher" "$launcher"
    mv -fT -- "$tmp/config.json" config.json
    echo 'Standalone configuration installed. Start Symphony and resume when ready.'
  fi
)

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  [[ $# == 1 && ( $1 == apply || $1 == rollback ) ]] || fail 'Usage: migrate-standalone.sh apply|rollback'
  (( EUID == 0 )) || fail 'Run as the Marketplace VM administrator.'
  bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
  [[ $(systemctl show -p ActiveState --value symphony-marketplace.service) == inactive ]] ||
    fail 'Drain Symphony and stop symphony-marketplace.service before changing dispatch.'
  migrate_files "$1" /etc/symphony-marketplace /usr/local/sbin/symphony-marketplace-start "$bundle/bootstrap.sh"
fi
