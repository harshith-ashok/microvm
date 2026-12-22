#!/bin/bash
# Removes what net/setup.sh made: the firewall table, the taps and the bridge. Stop the service and its VMs first.
set -euo pipefail

BRIDGE=${BRIDGE:-${MICROVM_NET_BRIDGE:-mvmbr0}}
TAP_PREFIX=${TAP_PREFIX:-${MICROVM_NET_TAP_PREFIX:-mvmtap}}
POOL=${POOL:-${MICROVM_NET_POOL:-128}}

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

nft delete table inet microvm 2>/dev/null || true
for i in $(seq 0 $((POOL - 1))); do
    ip link del "$TAP_PREFIX$i" 2>/dev/null || true
done
ip link del "$BRIDGE" 2>/dev/null || true
rm -f /etc/sysctl.d/99-microvm.conf
echo "network removed"
