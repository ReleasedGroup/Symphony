#!/usr/bin/env bash
set -euo pipefail
image="${1:?Pass the local or pulled Symphony image}"
docker run --rm --network none --entrypoint /bin/sh "$image" -ec '
  test "$(id -u)" -ne 0
  test "$(uname -m)" = x86_64
  test -s /app/Symphony.dll || { echo "Published Symphony.dll missing" >&2; exit 1; }
  test -x /entrypoint.sh
  git --version
  gh --version
  node --version
  npm --version
  codex --version
  codex app-server --help >/dev/null
'

# Exercise the image's actual entrypoint and argument forwarding without credentials.
version="$(docker run --rm --network none "$image" --version)"
printf '%s\n' "$version"
if [[ -n ${2:-} ]]; then
  [[ "$version" == "Symphony $2" ]]
fi
grep -q '^Symphony ' <<< "$version"

# Reproduce the Marketplace mount layout with the exact TOML shipped in bootstrap.
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
sed -n "/<<'CODEX_CONFIG'$/,/^CODEX_CONFIG$/{ /<<'CODEX_CONFIG'$/d; /^CODEX_CONFIG$/d; p; }" \
  "$(dirname "$0")/../azure-marketplace/bootstrap.sh" > "$fixture/config.toml"
test -s "$fixture/config.toml"
chmod 0444 "$fixture/config.toml"
codex_home=/home/symphony/.codex
probe=(docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges
  --entrypoint /bin/sh -e "CODEX_HOME=$codex_home"
  --mount "type=bind,source=$fixture/config.toml,target=$codex_home/config.toml,readonly")
"${probe[@]}" "$image" -ec '
  test "$(id -u)" -ne 0
  test "$(stat -c %u:%g "$CODEX_HOME")" = "$(id -u):$(id -g)"
  test "$(stat -c %a "$CODEX_HOME")" = 700
  test -r "$CODEX_HOME/config.toml" && test ! -w "$CODEX_HOME/config.toml"
  codex --version && codex app-server --help >/dev/null && codex features list >/dev/null
'
# A readable configuration alone must not mask an unwritable state directory.
mkdir "$fixture/locked"
touch "$fixture/locked/config.toml"
chmod 0555 "$fixture/locked"
"${probe[@]}" --mount "type=bind,source=$fixture/locked,target=$codex_home,readonly" "$image" -ec '
  test -r "$CODEX_HOME/config.toml"
  codex --version && codex app-server --help >/dev/null
  if codex features list >/dev/null 2>&1; then exit 1; fi
'
chmod 0700 "$fixture/locked"
