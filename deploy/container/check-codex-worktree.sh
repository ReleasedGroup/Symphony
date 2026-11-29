#!/bin/sh
set -eu
umask 077

worktrees=$(cd "${1:?Pass the instance worktrees directory}" && pwd -P)
probe=$(mktemp -d "$worktrees/.codex-preflight.XXXXXX")
trap 'rm -rf -- "$probe"' EXIT
cd "$probe"
# Exercise the pinned CLI's workspace-write sandbox without an API key or model call.
if ! codex sandbox --permissions-profile :workspace -- /bin/sh -ec '
  printf "ready\n" > .symphony-probe
  test "$(cat .symphony-probe)" = ready
'; then
  echo "Codex could not read and write a worktree in its Linux workspace sandbox. Check the sandbox error above." >&2
  exit 1
fi
test "$(cat .symphony-probe)" = ready
