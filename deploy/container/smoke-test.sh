#!/usr/bin/env bash
set -euo pipefail
image="${1:?Pass the local or pulled Symphony image}"
docker run --rm --network none --entrypoint /bin/sh "$image" -ec '
  test "$(id -u)" -ne 0
  test "$(uname -m)" = x86_64
  test -s /app/Symphony.dll || { echo "Published Symphony.dll missing" >&2; exit 1; }
  test -x /entrypoint.sh
  test -r /opt/symphony/dotnet-check.cjs
  dotnet --list-sdks | grep -E "^10[.]"
  dotnet msbuild -version -nologo
  git --version
  gh --version
  node --version
  npm --version
  codex --version
  codex app-server --help >/dev/null
  cloud_cli=/opt/symphony-cloud-cli/node_modules/.bin/codex
  "$cloud_cli" --version
  for action in exec list status diff; do "$cloud_cli" cloud "$action" --help >/dev/null; done
'

# Exercise the packaged bridge and actual CLI without contacting a cloud account.
docker run --rm -i --network none --entrypoint /usr/bin/python3 "$image" -I -B - <<'PY'
from pathlib import Path
import sys, tempfile
sys.path.insert(0, '/opt/symphony')
from cloud_tasks import run_cli
with tempfile.TemporaryDirectory() as home:
    Path(home, "config.toml").write_text('model = "gpt-6.3-astra"\nmodel_reasoning_effort = "persistent"\n')
    try:
        run_cli(Path(home), ['list', '--env', 'fixture', '--limit', '10', '--json'])
    except ValueError as error:
        assert 'Reconnect the ChatGPT account' in str(error), error
    else:
        raise AssertionError('Cloud tasks must require a connected ChatGPT account')
PY

# Exercise the image's actual entrypoint and argument forwarding without credentials.
version="$(docker run --rm --network none "$image" --version)"
printf '%s\n' "$version"
if [[ -n ${2:-} ]]; then
  [[ "$version" == "Symphony $2" ]]
fi
grep -q '^Symphony ' <<< "$version"

# Reproduce the Marketplace mount layout with the exact TOML shipped in bootstrap.
fixture=$(mktemp -d)
chmod 0755 "$fixture"
state_volume=""
codex_volume=""
cleanup() {
  if [[ -n $state_volume ]]; then docker volume rm "$state_volume" >/dev/null; fi
  if [[ -n $codex_volume ]]; then docker volume rm "$codex_volume" >/dev/null; fi
  if [[ -d $fixture/locked ]]; then chmod u+w "$fixture/locked"; fi
  rm -rf -- "$fixture"
}
trap cleanup EXIT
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
  probe=$(mktemp "$CODEX_HOME/.symphony-write.XXXXXX")
  rm -- "$probe"
  codex --version && codex app-server --help >/dev/null && codex features list >/dev/null
'
# A readable configuration alone must not mask an unwritable state directory.
mkdir "$fixture/locked"
touch "$fixture/locked/config.toml"
chmod 0444 "$fixture/locked/config.toml"
chmod 0555 "$fixture/locked"
"${probe[@]}" --mount "type=bind,source=$fixture/locked,target=$codex_home,readonly" "$image" -ec '
  test -r "$CODEX_HOME/config.toml"
  if mktemp "$CODEX_HOME/.symphony-write.XXXXXX" >/dev/null 2>&1; then exit 1; fi
'

# Start from a restored volume containing private, root-owned data. Run the real
# installer and both storage stages with the same users and mounts as the VM.
state_volume=$(docker volume create)
codex_volume=$(docker volume create)
volumes=(--mount "type=volume,source=$state_volume,target=/var/lib/symphony"
         --mount "type=volume,source=$codex_volume,target=$codex_home")
offline=(docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges)
"${offline[@]}" -i "$image" install --marketplace-workflow > "$fixture/installed.md" <<'JSON'
{"githubOwner":"example","githubRepo":"fixture","baseBranch":"main","labels":["symphony-approved"],"pollSeconds":600,"maxAgents":5,"maxTurns":20,"turnSeconds":3600,"stallSeconds":300}
JSON
chmod 0444 "$fixture/installed.md"
initializer=("${offline[@]}" --read-only --user 0:0 --cap-add CHOWN --cap-add DAC_OVERRIDE "${volumes[@]}")
"${initializer[@]}" --entrypoint /bin/sh "$image" -ec '
  umask 077
  printf restored > /var/lib/symphony/data/fixture
'
"${initializer[@]}" --entrypoint /opt/symphony/marketplace-storage.sh "$image" --own-volumes
worker=("${offline[@]}" --entrypoint /bin/sh -e "CODEX_HOME=$codex_home" "${volumes[@]}"
        --mount "type=bind,source=$fixture/config.toml,target=/config/installed-codex.toml,readonly"
        --mount "type=bind,source=$fixture/installed.md,target=/config/installed-WORKFLOW.md,readonly")
"${worker[@]}" "$image" -ec '
  /opt/symphony/marketplace-storage.sh --prepare-instance
  cd /var/lib/symphony
  cmp config/WORKFLOW.md /config/installed-WORKFLOW.md
  test ! -w /config/installed-WORKFLOW.md
  test "$(cat data/fixture)" = restored && echo changed > data/fixture
  git init -q -b main workspaces/repo
  git -C workspaces/repo -c user.name=Fixture -c user.email=fixture@example.invalid commit -q --allow-empty -m initial
  git -C workspaces/repo worktree add -q -b issue-106 ../worktrees/issue-106
  echo edited > workspaces/worktrees/issue-106/README.md
  test "$(cat workspaces/worktrees/issue-106/README.md)" = edited
  codex features list >/dev/null
  cmp "$CODEX_HOME/config.toml" /config/installed-codex.toml
  test ! -w /config/installed-codex.toml
  printf "\n# Saved instance customization.\n" >> "$CODEX_HOME/config.toml"
  test -w config/appsettings.json
  printf "\nSaved instructions.\n" >> config/WORKFLOW.md
  echo saved > "$CODEX_HOME/fixture"
'
"${worker[@]}" "$image" -ec '
  /opt/symphony/marketplace-storage.sh --prepare-instance
  test "$(tail -1 /var/lib/symphony/config/WORKFLOW.md)" = "Saved instructions."
  test "$(cat "$CODEX_HOME/fixture")" = saved
  test "$(tail -1 "$CODEX_HOME/config.toml")" = "# Saved instance customization."
'
