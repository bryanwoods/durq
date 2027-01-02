#!/bin/sh
# Runs durq in a virtual Linux machine and kills the machine under load, over and over.
# Unlike kill -9 on the process, this loses everything the guest had not yet synced. After every boot it
# checks that no acknowledged job was lost. Usage: scripts/powercut.sh [CUTS] [MACHINES] [FILE SYSTEMS]. Needs Docker.
set -eu
cd "$(dirname "$0")/.."
context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.30/tools/install/install.sh -o "$context/install.sh"
docker build -q -t durq-powercut -f scripts/powercut/Dockerfile "$context" > /dev/null
kvm=; [ ! -e /dev/kvm ] || kvm="--device /dev/kvm"
# shellcheck disable=SC2086
docker run --rm $kvm -v "$PWD:/src:ro" durq-powercut sh /src/scripts/powercut/inside.sh "${1:-120}" "${2:-3}" "${3:-ext4,xfs,btrfs}" "${REPLAY:-}"
