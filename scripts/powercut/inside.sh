#!/bin/sh
# Runs in the container: builds durq and a guest to run it, then cuts its power over and over.
set -eu
cuts=$1 machines=$2 systems=$3
cp -r /src /w && cd /w && rm -rf .blood
blood build durq.main --release -o /durq
r=/vm/root
mkdir -p $r/bin $r/proc $r/sys $r/dev $r/data $r/tmp
cp /bin/busybox $r/bin/; cp /durq $r/durq; cp "$(command -v socat)" $r/socat; cp scripts/powercut/init $r/init
chmod +x $r/init scripts/powercut/machine
for f in $(ldd /durq "$(command -v socat)" | grep -o '/[^ ]*\.so[^ ]*' | sort -u); do mkdir -p "$r$(dirname "$f")"; cp -L "$f" "$r$f"; done
k=$(ls /lib/modules)
for m in virtio_pci virtio_blk virtio_net ext4 xfs btrfs crc32c_generic; do
    modprobe -S "$k" --show-depends $m 2>/dev/null | sed -n 's/^insmod \([^ ]*\).*/\1/p'
done | awk '!seen[$0]++' | while read -r f; do
    o=/$(basename "$f" .xz)
    case $f in *.xz) xz -dc "$f" > "$r$o" ;; *) cp "$f" "$r$o" ;; esac
    echo "$o" >> $r/modules.order
done
touch $r/modules.order
(cd $r && find . | cpio -o -H newc --quiet | gzip -1 > /vm/initrd)
cp /boot/vmlinu?-"$k" /vm/kernel
pids= i=0
while [ $i -lt "$machines" ]; do
    # One file system after another, in turn.
    FS=$(echo "$systems" | cut -d, -f$((i % $(echo "$systems" | tr , '\n' | wc -l) + 1)))
    export FS
    echo "shard $i runs on $FS"
    python3 scripts/kill9.py /w/scripts/powercut/machine /vm/disk$i $((7400 + i)) $((cuts / machines)) $i 2.5 &
    pids="$pids $!"; i=$((i + 1))
done
failed=0
for p in $pids; do wait "$p" || failed=1; done
exit $failed
