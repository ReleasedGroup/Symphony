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
  for file in github_publication.py git_reconciliation.py workspace_context.py workspace_broker.py workspace_policy.py workspace-checks.sh; do
    cmp -s "$tmp/$file" "$(dirname -- "$bootstrap")/$file" || fail "The engine and $file must come from the same release."
  done
  for file in docs_intake.py docs_draft_broker.py docs_service.py docs_isolation.py markdown_drafts.py tool-catalog.json; do
    cmp -s "$tmp/$file" "/usr/local/lib/symphony-docs/$file" || fail "Host helper $file also needs an upgrade. Use a fresh installation."
  done
)

migrate_files() (
  local action=$1 config_dir=$2 launcher=$3 bootstrap=$4 image=${5:-} publisher=$6
  local new_publisher="$(dirname -- "$bootstrap")/github_publication.py"
  local context="$(dirname -- "$publisher")/workspace_context.py" new_context="$(dirname -- "$bootstrap")/workspace_context.py"
  local helper="$(dirname -- "$publisher")/git_reconciliation.py" new_helper="$(dirname -- "$bootstrap")/git_reconciliation.py"
  cd "$config_dir"
  exec 9>dispatch-maintenance.lock
  flock -n 9 || fail 'Another dispatch migration is in progress.'
  backup=dispatch-before-standalone
  tmp=$(mktemp -d .dispatch-migration.XXXXXX)
  staged_launcher=$(mktemp "${launcher}.XXXXXX")
  staged_publisher=$(mktemp "${publisher}.XXXXXX")
  staged_context=$(mktemp "${context}.XXXXXX")
  staged_helper=$(mktemp "${helper}.XXXXXX")
  trap 'rm -rf -- "$tmp"; rm -f -- "$staged_launcher" "$staged_publisher" "$staged_context" "$staged_helper"' EXIT
  hash() { sha256sum -- "$1" | cut -d' ' -f1; }
  # v0.1.23 uses the same sockets. Its publisher and launcher are replaced together.
  legacy=e49f35bc4e5dc15ffecbdf94f3450e46bd822c5ce235695f42b68c9bc2d29b40
  compatible=dc0eec5a2adc7c43bb658aedd5769dd87ea16f43bc84063c7753ee04618dc50c
  legacy_publisher=586ddb0ab61bed0ea917328ad5f48d104a3686998e4e9f6df5cb308c8ce360e6
  legacy_context=108a7d65f0be9f9cbab3ac74af6bf8b71a7f14d127369f41480315676f88f945
  prior_publisher=aaa82f2632d3619b69845614faf4c3daa767514c21cf51d95581b8d49e25bc1c
  prior_context=9bfc25f571964f7023710a1b9280a181e7966e55a8cb2854fb994117c76975cb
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
    [[ $(hash "$publisher") == "$legacy_publisher" || $(hash "$publisher") == "$prior_publisher" ]] || cmp -s -- "$publisher" "$new_publisher" ||
      fail 'The installed GitHub publisher has local changes. Inspect it before migrating.'
    [[ $(hash "$context") == "$legacy_context" || $(hash "$context") == "$prior_context" ]] || cmp -s -- "$context" "$new_context" ||
      fail 'The installed GitHub context helper has local changes. Inspect it before migrating.'
    [[ ! -e $helper ]] || cmp -s "$helper" "$new_helper" || fail 'The installed Git reconciliation helper has local changes.'
    if jq -e '.dispatchMode == "standalone"' config.json >/dev/null; then
      [[ $current == "$updated" ]] || fail 'Standalone configuration has a different launcher.'
      cmp -s "$publisher" "$new_publisher" || fail 'Standalone configuration has a different publisher.'
      cmp -s "$context" "$new_context" || fail 'Standalone configuration has a different GitHub context helper.'
      cmp -s "$helper" "$new_helper" || fail 'Standalone configuration needs the matching Git reconciliation helper.'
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
    cp -- "$publisher" "$tmp/saved/publisher"
    cp -- "$new_publisher" "$tmp/saved/standalone-publisher"
    cp -- "$context" "$tmp/saved/context"
    cp -- "$new_context" "$tmp/saved/standalone-context"
    if [[ -f $helper ]]; then cp -- "$helper" "$tmp/saved/helper"; fi
    cp -- "$new_helper" "$tmp/saved/standalone-helper"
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
  cmp -s "$publisher" "$backup/publisher" || cmp -s "$publisher" "$backup/standalone-publisher" ||
    fail 'The installed GitHub publisher changed since the backup.'
  if [[ -f $backup/context ]]; then
    cmp -s "$context" "$backup/context" || cmp -s "$context" "$backup/standalone-context" ||
      fail 'The installed GitHub context helper changed since the backup.'
  fi
  if [[ -f $backup/standalone-helper && -e $helper ]]; then
    cmp -s "$helper" "$backup/standalone-helper" || fail 'The installed Git reconciliation helper changed since the backup.'
  fi
  if [[ $action == rollback ]]; then
    cp -- "$backup/config.json" "$tmp/config.json"
    mv -fT -- "$tmp/config.json" config.json
    install -m 0700 "$backup/launcher" "$staged_launcher"
    mv -fT -- "$staged_launcher" "$launcher"
    install -m 0644 "$backup/publisher" "$staged_publisher"
    mv -fT -- "$staged_publisher" "$publisher"
    if [[ -f $backup/context ]]; then
      install -m 0644 "$backup/context" "$staged_context"
      mv -fT -- "$staged_context" "$context"
    fi
    if [[ -f $backup/standalone-helper && ! -f $backup/helper ]]; then rm -f -- "$helper"; fi
    if [[ -f $backup/helper ]]; then install -m 0644 "$backup/helper" "$staged_helper"; mv -fT -- "$staged_helper" "$helper"; fi
    echo 'Restored the saved managed configuration. Start Symphony to apply it.'
  else
    [[ $updated == "$expected" ]] || fail 'Use the same release checkout that created this migration backup.'
    cmp -s "$backup/standalone-publisher" "$new_publisher" || fail 'Use the matching release GitHub publisher.'
    cmp -s "${backup}/standalone-context" "$new_context" || fail 'Use the matching release GitHub context helper.'
    cmp -s "$backup/standalone-helper" "$new_helper" || fail 'Use the matching release Git reconciliation helper.'
    [[ -z $image || $image == "$(jq -er .symphonyImage "$tmp/config.json")" ]] || fail 'The image differs from the saved migration.'
    install -m 0644 "$backup/standalone-helper" "$staged_helper"
    mv -fT -- "$staged_helper" "$helper"
    install -m 0644 "$backup/standalone-publisher" "$staged_publisher"
    mv -fT -- "$staged_publisher" "$publisher"
    install -m 0644 "$backup/standalone-context" "$staged_context"
    mv -fT -- "$staged_context" "$context"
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
    bash "$bundle/workspace-checks.sh" check
  fi
  migrate_files "$1" /etc/symphony-marketplace /usr/local/sbin/symphony-marketplace-start "$bundle/bootstrap.sh" "$image" /usr/local/lib/symphony-docs/github_publication.py
  if [[ $1 == apply ]]; then
    bash "$bundle/workspace-checks.sh" install
  else
    bash "$bundle/workspace-checks.sh" rollback
  fi
  # A deliberate start of the new or restored version gets a fresh startup allowance.
  systemctl reset-failed symphony-marketplace.service
fi
