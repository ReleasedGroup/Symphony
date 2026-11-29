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

workflow="$state/config/WORKFLOW.md"
if [ -L "$workflow" ]; then
  echo "Expected a regular workflow file at $workflow." >&2
  exit 1
fi
if [ ! -e "$workflow" ]; then
  seed=$(mktemp "$state/config/.workflow.XXXXXX")
  trap 'rm -f "$seed"' EXIT
  cp /config/installed-WORKFLOW.md "$seed"
  # Publish a complete initial file once, including when two prepares overlap.
  ln -T "$seed" "$workflow" || [ -f "$workflow" ]
fi
[ -f "$workflow" ] && [ -r "$workflow" ] && [ -w "$workflow" ]
