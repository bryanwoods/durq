#!/bin/sh
# Kills `durq serve` with SIGKILL under load, over and over, and checks after every restart that no
# acknowledged job was lost. Usage: scripts/kill9.sh [ITERATIONS] [SHARDS]
#
# SIGKILL leaves the operating system running, so this checks recovery from a killed process, not
# from power loss. The simulator covers power loss.
set -eu
cd "$(dirname "$0")/.."
total=${1:-1000}
shards=${2:-4}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
blood build durq.main --release -o "$work/durq"
pids=
i=0
while [ "$i" -lt "$shards" ]; do
    python3 scripts/kill9.py "$work/durq" "$work/shard$i" $((7400 + i)) $((total / shards)) "$i" &
    pids="$pids $!"
    i=$((i + 1))
done
failed=0
for p in $pids; do wait "$p" || failed=1; done
exit $failed
