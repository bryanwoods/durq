#!/bin/sh
# Records every write and flush durq causes on a disk in a virtual Linux machine, then rebuilds the disk as
# a power cut may leave it: whole up to some flush, with any of the later writes missing. durq must start on
# each such disk and have everything it answered for. See scripts/powercut/replay.py.
# Usage: scripts/drivecache.sh [SECONDS OF LOAD] [SECONDS OF REPLAY] [FILE SYSTEMS]. Needs Docker.
set -eu
REPLAY="${2:-60}" exec "$(dirname "$0")/powercut.sh" "${1:-10}" 1 "${3:-ext4,xfs,btrfs}"
