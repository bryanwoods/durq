# A Linux machine to pull the plug on. Built and run by scripts/powercut.sh.
FROM debian:trixie-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    clang lld libc6-dev curl ca-certificates git python3 busybox-static socat e2fsprogs xfsprogs btrfs-progs dmsetup cpio kmod xz-utils \
    qemu-system-arm qemu-system-x86 ipxe-qemu seabios >/dev/null \
 && apt-get install -y -qq --no-install-recommends linux-image-$(dpkg --print-architecture) >/dev/null
COPY install.sh /install.sh
RUN sh /install.sh --version 0.0.30
ENV PATH=/root/.blood/bin:$PATH
