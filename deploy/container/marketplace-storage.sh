#!/bin/sh
set -eu
umask 077

state=/var/lib/symphony
codex_home=/home/symphony/.codex
case "${1:-}" in
  --own-volumes) [ "$(id -u)" = 0 ] || exit 2 ;;
  --prepare-instance) [ "$(id -u)" != 0 ] || exit 2 ;;
  *) exit 2 ;;
esac

for dir in "$state" "$state/config" "$state/data" "$state/workspaces" "$state/workspaces/worktrees" "$codex_home"; do
  if [ -L "$dir" ]; then
    echo "Expected a storage directory at $dir." >&2
    exit 1
  fi
  mkdir -p "$dir"
  if [ "$1" = "--prepare-instance" ]; then
    chmod u+rwx "$dir"
  fi
done

if [ "$1" = "--own-volumes" ]; then
  # These two named volumes are the only writable mounts in the offline initializer.
  # Repair imported root-owned state without following links or crossing mount points.
  for volume in "$state" "$codex_home"; do
    find "$volume" -xdev \( ! -user symphony -o ! -group symphony \) -exec chown -h symphony:symphony {} +
  done
  exit 0
fi

for dir in "$state/config" "$state/data" "$state/workspaces" "$state/workspaces/worktrees" "$codex_home"; do
  probe=$(mktemp "$dir/.symphony-write.XXXXXX")
  printf 'ok\n' > "$probe"
  [ "$(cat "$probe")" = ok ]
  rm "$probe"
done

seed_file() {
  destination=$1
  source=$2
  [ ! -L "$destination" ] || { echo "Invalid configuration file." >&2; exit 1; }
  if [ ! -e "$destination" ]; then
    seed=$(mktemp "${destination}.XXXXXX")
    trap 'rm -f "$seed"' EXIT
    cp "$source" "$seed"
    ln -T "$seed" "$destination" || [ -f "$destination" ]
    rm -f "$seed"
    trap - EXIT
  fi
  [ -f "$destination" ] && [ -r "$destination" ] && [ -w "$destination" ]
}

seed_file "$state/config/WORKFLOW.md" /config/installed-WORKFLOW.md
seed_file "$codex_home/config.toml" /config/installed-codex.toml
CODEX_HOME="$codex_home" python3 -I -B /opt/symphony/workspace_config.py --upgrade-default-instructions
seed_file "$state/config/appsettings.json" /opt/symphony/marketplace-appsettings.json
