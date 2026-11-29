#!/usr/bin/env bash
# Entry point for Azure Managed Run Command. The selected release owns its host services.
set -euo pipefail
umask 077
export DEBIAN_FRONTEND=noninteractive
apt-get -qq -o DPkg::Lock::Timeout=180 update
apt-get -qq -o DPkg::Lock::Timeout=180 install -y docker.io git iptables jq curl ca-certificates openssl >/dev/null
image=$(printf '%s' "${SYMPHONY_CONFIG_B64:?}" | base64 -d |
  jq -er '.symphonyImage | select(test("^[a-z0-9]+([.:-][a-z0-9]+)+(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[a-f0-9]{64}$"))')
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image" >/dev/null
bundle=$(mktemp -d)
container=''
cleanup() {
  if [[ -n $container ]]; then docker rm -v "$container" >/dev/null; fi
  rm -rf -- "$bundle"
}
trap cleanup EXIT
container=$(docker create --network none --read-only --cap-drop ALL "$image")
docker cp "$container:/opt/symphony/marketplace-host/." "$bundle/"
cd "$bundle"
if [[ -n $(find . ! -type f ! -type d -print -quit) ]] ||
   ! printf '%s' "${SYMPHONY_HOST_MANIFEST_B64:?}" | base64 -d | sha256sum --strict --check --quiet -; then
  echo 'The host programs differ from the Marketplace ZIP. Supply the matching release image digest.' >&2
  exit 3
fi
/bin/bash "$bundle/bootstrap.sh"
