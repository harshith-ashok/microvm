#!/bin/bash
# Makes the network for the microVMs: one bridge, a pool of taps owned by your user, and the firewall rules.
# Run it once as root. It is safe to run again. Taps and rules do not survive a reboot: run it at boot (deploy/microvm-net.service).
#
#   sudo net/setup.sh                 make or repair everything
#   net/setup.sh --print-rules        print the firewall rules and change nothing
#
# Settings (environment): BRIDGE, TAP_PREFIX, POOL, SUBNET, OWNER. They match the MICROVM_NET_* settings of the service.
set -euo pipefail

BRIDGE=${BRIDGE:-${MICROVM_NET_BRIDGE:-mvmbr0}}
TAP_PREFIX=${TAP_PREFIX:-${MICROVM_NET_TAP_PREFIX:-mvmtap}}
POOL=${POOL:-${MICROVM_NET_POOL:-128}}
SUBNET=${SUBNET:-${MICROVM_NET_SUBNET:-10.20.0.0/24}}
OWNER=${OWNER:-${SUDO_USER:-}}

# The gateway is the first address of the subnet. The service uses the same rule.
BASE=${SUBNET%/*}
PREFIX=${SUBNET#*/}
GATEWAY=${BASE%.*}.$(( ${BASE##*.} + 1 ))

rules() {
    cat <<RULES
table inet microvm {
    # Packets that a VM sends to the host itself. Only ping works, so that you can test the link.
    chain input {
        type filter hook input priority filter - 1; policy accept;
        iifname "$BRIDGE" icmp type echo-request accept
        iifname "$BRIDGE" drop
    }

    # Packets that a VM sends through the host. VMs reach each other and the internet. They do not reach the host's networks.
    chain forward {
        type filter hook forward priority filter - 1; policy accept;
        iifname "$BRIDGE" oifname "$BRIDGE" accept
        iifname "$BRIDGE" meta nfproto ipv6 drop
        iifname "$BRIDGE" ip saddr != $SUBNET drop
        iifname "$BRIDGE" ip daddr { 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4 } drop
        iifname "$BRIDGE" accept
        oifname "$BRIDGE" ct state established,related accept
        oifname "$BRIDGE" drop
    }

    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr $SUBNET oifname != "$BRIDGE" masquerade
    }
}
RULES
}

if [ "${1:-}" = "--print-rules" ]; then
    rules
    exit 0
fi

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[ -n "$OWNER" ] && [ "$OWNER" != root ] || { echo "run with sudo from your own account: the taps must belong to the user that runs the service"; exit 1; }
id "$OWNER" >/dev/null

if ! ip link show "$BRIDGE" >/dev/null 2>&1; then
    ip link add name "$BRIDGE" type bridge
fi
ip link set dev "$BRIDGE" type bridge stp_state 0
ip addr replace "$GATEWAY/$PREFIX" dev "$BRIDGE"
ip link set dev "$BRIDGE" up

for i in $(seq 0 $((POOL - 1))); do
    tap=$TAP_PREFIX$i
    ip link show "$tap" >/dev/null 2>&1 || ip tuntap add dev "$tap" mode tap user "$OWNER"
    ip link set dev "$tap" master "$BRIDGE"
    ip link set dev "$tap" up
done

sysctl -qw net.ipv4.ip_forward=1
printf 'net.ipv4.ip_forward = 1\n' > /etc/sysctl.d/99-microvm.conf

nft delete table inet microvm 2>/dev/null || true
rules | nft -f -

echo "network ready: bridge $BRIDGE ($GATEWAY/$PREFIX), $POOL taps ($TAP_PREFIX 0-$((POOL - 1))) owned by $OWNER"
echo "start the service with MICROVM_NET=1"
