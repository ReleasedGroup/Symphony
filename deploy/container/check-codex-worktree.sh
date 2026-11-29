#!/bin/sh
set -eu
umask 077
worktrees=$(cd "${1:?Pass the instance worktrees directory}" && pwd -P)
probe=$(mktemp -d "$worktrees/.codex-preflight.XXXXXX")
settings="/home/symphony/.codex/issues/${probe##*/}"
trap 'rm -rf -- "$probe" "$settings"' EXIT
cd "$probe"
/usr/bin/python3 -I -B /opt/symphony/check-workspace-tools.py
