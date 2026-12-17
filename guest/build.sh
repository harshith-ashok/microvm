#!/bin/bash
# Builds the guest image: Alpine Linux + python3 + the agent.
# Usage: sudo guest/build.sh [output.ext4]        (root is needed for the chroot that installs python)
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
OWNER=${SUDO_USER:-root}
OUT=${1:-$(getent passwd "$OWNER" | cut -d: -f6)/agent.ext4}
SIZE_MB=${SIZE_MB:-128}
ALPINE=${ALPINE:-3.25.1}                          # pinned: change on purpose, not by accident
ARCH=$(uname -m)
URL=https://dl-cdn.alpinelinux.org/alpine/v${ALPINE%.*}/releases/$ARCH/alpine-minirootfs-$ALPINE-$ARCH.tar.gz

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

CACHE=$HERE/.cache
mkdir -p "$CACHE"
TARBALL=$CACHE/$(basename "$URL")
if [ ! -f "$TARBALL" ]; then
    curl -fsSL -o "$TARBALL" "$URL"
    curl -fsSL -o "$TARBALL.sha256" "$URL.sha256"
fi
(cd "$CACHE" && sha256sum -c "$(basename "$TARBALL").sha256") # verify

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
ROOT=$WORK/root
mkdir "$ROOT"
tar -xzf "$TARBALL" -C "$ROOT"

# install python inside the new root: it needs DNS, and /dev/null for the package scripts
cp -L /etc/resolv.conf "$ROOT/etc/resolv.conf"
mknod -m 666 "$ROOT/dev/null" c 1 3
chroot "$ROOT" /sbin/apk add --no-cache python3
rm -f "$ROOT/dev/null" "$ROOT/etc/resolv.conf"

install -m 644 "$HERE/agent.py" "$ROOT/agent.py"
install -m 755 "$HERE/init.sh" "$ROOT/init"      # the kernel looks for a file named /init

USED=$(du -sm "$ROOT" | cut -f1)
[ "$USED" -lt $((SIZE_MB - 16)) ] || { echo "the files take ${USED} MB, too much for ${SIZE_MB} MB: set SIZE_MB"; exit 1; }

rm -f "$OUT"
truncate -s "${SIZE_MB}M" "$OUT"
mkfs.ext4 -F -q -d "$ROOT" "$OUT"
e2fsck -fn "$OUT" >/dev/null
chown "$OWNER": "$OUT" "$CACHE" "$CACHE"/*
chown "$OWNER": "$OUT"
echo "built $OUT: Alpine $ALPINE, ${USED} MB of files in a ${SIZE_MB} MB image"