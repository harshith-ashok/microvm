"""Addresses and taps for the VM network.

The host has one bridge. Each VM has one tap, taken from a pool that `net/setup.sh` made once.
The pool index decides everything about a VM: the tap name, the IP address and the MAC address.
The same tap always means the same address. A VM that takes over a tap cannot meet a stale ARP entry.
"""
import ipaddress
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

HOSTNAME = re.compile(r"[^a-z0-9-]+")
FIRST_HOST = 10                    # the VM with index 0 gets <network>.10. The addresses below are for the host.


class NetworkError(Exception):
    pass


@dataclass(frozen=True)
class NetConfig:
    bridge: str = "mvmbr0"
    tap_prefix: str = "mvmtap"
    pool_size: int = 128
    subnet: str = "10.20.0.0/24"
    dns: tuple[str, ...] = ("1.1.1.1", "8.8.8.8")

    def __post_init__(self) -> None:
        network = ipaddress.ip_network(self.subnet)
        if network.version != 4:
            raise NetworkError("only IPv4 is supported")
        room = network.num_addresses - 2 - FIRST_HOST + 1
        if not 1 <= self.pool_size <= min(room, 65535):
            raise NetworkError(f"pool_size must be between 1 and {min(room, 65535)} for {self.subnet}")
        for server in self.dns:
            ipaddress.ip_address(server)                   # a bad name raises ValueError here, not in the guest

    @classmethod
    def from_env(cls, env) -> "NetConfig":
        return cls(bridge=env.get("MICROVM_NET_BRIDGE", cls.bridge),
                   tap_prefix=env.get("MICROVM_NET_TAP_PREFIX", cls.tap_prefix),
                   pool_size=int(env.get("MICROVM_NET_POOL", cls.pool_size)),
                   subnet=env.get("MICROVM_NET_SUBNET", cls.subnet),
                   dns=tuple(env.get("MICROVM_NET_DNS", " ".join(cls.dns)).split()))

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.ip_network(self.subnet)

    @property
    def gateway(self) -> str:
        return str(self.network.network_address + 1)

    def tap(self, index: int) -> str:
        return f"{self.tap_prefix}{index}"

    def ip(self, index: int) -> str:
        return str(self.network.network_address + FIRST_HOST + index)

    @staticmethod
    def mac(index: int) -> str:
        return f"02:fc:00:00:{index >> 8 & 255:02x}:{index & 255:02x}"      # 02: a private unicast address


def hostname_for(vm_id: str) -> str:
    """A host name has letters, digits and hyphens. A VM id may have more."""
    name = HOSTNAME.sub("-", vm_id.lower()).strip("-")[:63]
    return name or "vm"


class TapPool:
    """Which tap index belongs to which VM. It lives in memory. The driver writes a file for each VM,
    so a new service can read the pool back after a crash."""

    def __init__(self, config: NetConfig) -> None:
        self.config = config
        self._owner: dict[str, int] = {}         # key -> index. The key is the path of the VM's .net file.

    def adopt(self, work: Path) -> None:
        """Read the .net files that an earlier service left in the work folder."""
        for file in work.glob("*.net"):
            try:
                index = int(file.read_text().strip())
            except (OSError, ValueError):
                continue                          # a half-written file: the VM it belongs to never started
            if 0 <= index < self.config.pool_size and index not in self._owner.values():
                self._owner[str(file)] = index

    def take(self, key: str) -> int:
        if key in self._owner:
            return self._owner[key]
        used = set(self._owner.values())
        for index in range(self.config.pool_size):
            if index not in used:
                self._owner[key] = index
                return index
        raise NetworkError(f"all {self.config.pool_size} taps are in use. Make a bigger pool with net/setup.sh (POOL=...)")

    def give_back(self, key: str) -> None:
        self._owner.pop(key, None)

    def index_of(self, key: str) -> int | None:
        return self._owner.get(key)

    def in_use(self) -> int:
        return len(self._owner)

    def check_host(self) -> None:
        """Fail at the start with the fix, not at the first VM with a vague error."""
        sys_net = Path("/sys/class/net")
        if not (sys_net / self.config.bridge).exists():
            raise NetworkError(f"the bridge {self.config.bridge} does not exist. Run: sudo net/setup.sh")
        missing = [self.config.tap(i) for i in range(self.config.pool_size) if not (sys_net / self.config.tap(i)).exists()]
        if missing:
            raise NetworkError(f"{len(missing)} of {self.config.pool_size} taps are missing (first: {missing[0]}). Run: sudo net/setup.sh")


def interface_request(config: NetConfig, index: int) -> dict:
    """The body of PUT /network-interfaces/eth0 for Firecracker."""
    return {"iface_id": "eth0", "host_dev_name": config.tap(index), "guest_mac": config.mac(index)}


def restore_override(config: NetConfig, index: int) -> list[dict]:
    """The `network_overrides` of PUT /snapshot/load: the clone gets its own tap."""
    return [{"iface_id": "eth0", "host_dev_name": config.tap(index)}]


def guest_script(config: NetConfig, index: int, vm_id: str) -> str:
    """The shell script that the agent runs in the guest. It sets the MAC, the address, the route, DNS and the name.
    A restored VM has the state of the snapshot, so it runs this too, and every value here is the VM's own."""
    ip, mac, gateway = config.ip(index), config.mac(index), config.gateway
    name = hostname_for(vm_id)
    resolv = "".join(f"nameserver {server}\n" for server in config.dns)
    return "\n".join([
        "set -e",
        "ip link set dev lo up",
        "ip link set dev eth0 down",
        f"ip link set dev eth0 address {shlex.quote(mac)}",
        "ip addr flush dev eth0",
        f"ip addr add {shlex.quote(ip)}/{config.network.prefixlen} dev eth0",
        "ip link set dev eth0 up",
        "ip route del default 2>/dev/null || true",
        f"ip route add default via {shlex.quote(gateway)} dev eth0",
        f"printf %s {shlex.quote(resolv)} > /etc/resolv.conf",
        f"hostname {shlex.quote(name)}",
        f"printf '%s\\n' {shlex.quote(name)} > /etc/hostname",
    ])


@dataclass
class NetInfo:
    """What the API shows about a VM's network."""
    ip: str
    mac: str
    gateway: str
    tap: str
    dns: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ip": self.ip, "mac": self.mac, "gateway": self.gateway, "tap": self.tap, "dns": self.dns}


def info_for(config: NetConfig, index: int) -> NetInfo:
    return NetInfo(ip=config.ip(index), mac=config.mac(index), gateway=config.gateway, tap=config.tap(index), dns=list(config.dns))
