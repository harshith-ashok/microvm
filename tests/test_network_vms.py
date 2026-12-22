"""Tests of the VM network with real microVMs. They look at what a guest can and cannot reach.

They need /dev/kvm, the agent image and the network from net/setup.sh. They do not run without these:

    sudo net/setup.sh
    source env.sh
    export MICROVM_ROOTFS=<agent image> MICROVM_VSOCK=1 MICROVM_READY_MARKER=microvm-ready MICROVM_NET=1
    uv run pytest tests/test_network_vms.py -v

A test that needs the internet or a router skips itself when the host has none.
"""
import asyncio
import os
import socket
import uuid
from pathlib import Path

import pytest
from firecracker_driver import FirecrackerDriver
from network import NetConfig, TapPool
from test_exec import _real_vm_possible, make_real_driver

pytestmark = pytest.mark.anyio

CONFIG = NetConfig.from_env(os.environ)
possible = (_real_vm_possible() and os.environ.get("MICROVM_NET") == "1"
            and (Path("/sys/class/net") / CONFIG.bridge).exists())
real = pytest.mark.skipif(not possible, reason="needs /dev/kvm, the agent image, MICROVM_NET=1 and the network from net/setup.sh")

CONNECT = """
import socket, sys
s = socket.socket()
s.settimeout({timeout})
try:
    s.connect(({host!r}, {port}))
    print('connected')
except socket.timeout:
    print('timeout')
except ConnectionRefusedError:
    print('refused')
except OSError as e:
    print('unreachable')
"""


def new_driver(workdir, snapshots: bool = False) -> FirecrackerDriver:
    # A real driver with the network on. It takes taps from the pool that net/setup.sh made.
    base = make_real_driver(workdir)
    pool = TapPool(CONFIG)
    pool.check_host()
    return FirecrackerDriver(
        binary=base._binary, kernel=base._kernel, rootfs=base._rootfs, workdir=str(workdir), boot_args=base._boot_args,
        ready_marker=base._ready_marker, ready_timeout=30.0, vsock=True, disk_strategy="cp",
        snapshot_sizes=((1, 128),) if snapshots else (), net=pool)


def busy_taps(sysfs: str = "/sys/class/net") -> list[str]:
    # The taps of the pool that a process holds open. A tap with a process attached shows carrier 1.
    # A free tap shows carrier 0, and a tap that does not exist has no file.
    busy = []
    for i in range(CONFIG.pool_size):
        name = CONFIG.tap(i)
        try:
            if (Path(sysfs) / name / "carrier").read_text().strip() == "1":
                busy.append(name)
        except OSError:
            pass
    return busy


@pytest.fixture(autouse=True)
def taps_are_free():
    # A leftover Firecracker holds its tap. The next VM on that tap then fails inside Firecracker with "Resource busy".
    # Say what is wrong before the test starts.
    if possible and (busy := busy_taps()):
        pytest.fail(f"{len(busy)} taps are in use by another process ({', '.join(busy[:5])}). "
                    "Find the process with `pgrep -af firecracker`. Stop the service and the leftovers, then run the test again")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


async def run(drv, vm_id: str, cmd: str, timeout: float = 15.0) -> str:
    out = await drv.exec(vm_id, cmd, timeout)
    return out["stdout"].strip()


async def connect_from(drv, vm_id: str, host: str, port: int, wait: float = 3.0) -> str:
    # What a guest sees when it opens a TCP connection: connected, refused, timeout or unreachable.
    code = CONNECT.format(host=host, port=port, timeout=wait)
    assert '"' not in code and "$" not in code                    # the code goes into double quotes of a shell command
    return await run(drv, vm_id, f'python3 -c "{code}"', timeout=wait + 8)


@pytest.fixture
async def pair(tmp_path):
    # Two VMs on the network. The fixture gives the driver and the two ids, and stops the VMs at the end.
    drv = new_driver(tmp_path / "work")
    a, b = new_id(), new_id()
    try:
        await asyncio.gather(drv.boot(a, 1, 128), drv.boot(b, 1, 128))
        yield drv, a, b
    finally:
        await asyncio.gather(drv.stop(a), drv.stop(b))


@real
async def test_each_vm_has_its_own_address_and_name(pair):
    drv, a, b = pair
    info_a, info_b = drv.net_info(a), drv.net_info(b)
    assert info_a["ip"] != info_b["ip"] and info_a["mac"] != info_b["mac"]
    assert info_a["ip"] in await run(drv, a, "ip -4 addr show eth0")
    assert info_a["mac"] == await run(drv, a, "cat /sys/class/net/eth0/address")
    assert await run(drv, a, "hostname") == a
    assert "default via " + CONFIG.gateway in await run(drv, a, "ip route")


@real
async def test_vms_reach_each_other(pair):
    drv, a, b = pair
    out = await drv.exec(a, f"ping -c 2 -W 2 {drv.net_info(b)['ip']}", 15.0)
    assert out["exit_code"] == 0, out["stdout"] + out["stderr"]


@real
async def test_vms_open_connections_to_each_other(pair):
    # A server in a, a client in b. This is the traffic of a file system: TCP between nodes.
    drv, a, b = pair
    server = ("import socket; s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
              "s.bind(('0.0.0.0', 9100)); s.listen(); s.settimeout(10); c, _ = s.accept(); c.sendall(b'hello'); print('served')")
    client = ("import socket, time; time.sleep(1); s = socket.create_connection((" + repr(drv.net_info(a)["ip"]) + ", 9100), 5); "
              "print(s.recv(5).decode())")
    served, got = await asyncio.gather(run(drv, a, f'python3 -c "{server}"', 20), run(drv, b, f'python3 -c "{client}"', 20))
    assert served == "served" and got == "hello"


@real
async def test_a_vm_can_ping_the_gateway(pair):
    drv, a, _ = pair
    assert (await drv.exec(a, f"ping -c 1 -W 2 {CONFIG.gateway}", 10.0))["exit_code"] == 0


@real
async def test_a_vm_cannot_open_a_connection_to_the_host(pair):
    # A listener on the host that accepts every address. The guest can see the gateway address and the address
    # of the host's own network card. Both must time out: the firewall drops the packets.
    drv, a, _ = pair
    listener = socket.socket()
    listener.bind(("0.0.0.0", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("203.0.113.1", 9))                         # no packet is sent: this only picks our own address
        own = probe.getsockname()[0]
        probe.close()
        assert await connect_from(drv, a, CONFIG.gateway, port) == "timeout"
        if own != "0.0.0.0" and not own.startswith("127."):
            assert await connect_from(drv, a, own, port) == "timeout"
    finally:
        listener.close()


@real
async def test_the_listener_test_is_a_real_test(pair):
    # The control for the test above: the same listener on a VM is reachable. So a timeout means the firewall, not the code.
    drv, a, b = pair
    server = ("import socket; s = socket.socket(); s.bind(('0.0.0.0', 9101)); s.listen(); s.settimeout(10); s.accept(); print('up')")
    served, seen = await asyncio.gather(
        run(drv, a, f'python3 -c "{server}"', 20),
        _delayed_connect(drv, b, drv.net_info(a)["ip"], 9101))
    assert seen == "connected" and served == "up"


async def _delayed_connect(drv, vm_id, host, port):
    await asyncio.sleep(1.0)
    return await connect_from(drv, vm_id, host, port, wait=5.0)


def host_can_connect(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), 3).close()
        return True
    except OSError:
        return False


def host_gateway() -> str | None:
    # The default router of the host, from the routing table.
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1] == "00000000":
            return socket.inet_ntoa(bytes.fromhex(fields[2])[::-1])
    return None


@real
async def test_a_vm_reaches_the_internet(pair):
    if not host_can_connect("1.1.1.1", 443):
        pytest.skip("the host has no internet")
    drv, a, _ = pair
    assert await connect_from(drv, a, "1.1.1.1", 443, wait=6.0) == "connected"


@real
async def test_a_vm_resolves_names(pair):
    try:
        socket.gethostbyname("example.com")
    except OSError:
        pytest.skip("the host cannot resolve names")
    drv, a, _ = pair
    out = await run(drv, a, "python3 -c \"import socket; print(socket.gethostbyname('example.com'))\"", 15)
    assert out.count(".") == 3


@real
async def test_a_vm_cannot_reach_the_lan(pair):
    router = host_gateway()
    if router is None or not (router.startswith(("192.168.", "10.")) or router.startswith("172.")):
        pytest.skip("the host's router is not on a private address")
    if not host_can_connect(router, 80) and not _refused_by(router):
        pytest.skip("the router drops port 80 itself, so the test could not tell the firewall from the router")
    drv, a, _ = pair
    assert await connect_from(drv, a, router, 80) == "timeout"


@real
async def test_a_vm_cannot_reach_a_listener_on_the_lan(pair):
    # Start a listener on another machine of the LAN, for example `python3 -m http.server 8140`.
    # Then run the test with MICROVM_LAN_PROBE=<its address>:8140.
    target = os.environ.get("MICROVM_LAN_PROBE")
    if not target:
        pytest.skip("set MICROVM_LAN_PROBE=<address of a LAN listener>:<port> to run this test")
    host, _, port = target.rpartition(":")
    assert host_can_connect(host, int(port)), f"the host cannot connect to {target} either, so the test would prove nothing"
    drv, a, _ = pair
    assert await connect_from(drv, a, host, int(port)) == "timeout"


def _refused_by(host: str) -> bool:
    # True when the host gets a quick refusal: the router answers, so a timeout from a guest can only be the firewall.
    try:
        socket.create_connection((host, 80), 3).close()
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    return False


@real
async def test_a_stopped_vms_tap_is_used_again(tmp_path):
    drv = new_driver(tmp_path / "work")
    first, second = new_id(), new_id()
    try:
        await drv.boot(first, 1, 128)
        address = drv.net_info(first)
        await drv.stop(first)
        assert drv.net_info(first) is None
        await drv.boot(second, 1, 128)
        assert drv.net_info(second) == address                    # the same tap: the same address and MAC
        assert (await drv.exec(second, f"ping -c 1 -W 2 {CONFIG.gateway}", 10.0))["exit_code"] == 0
    finally:
        await asyncio.gather(drv.stop(first), drv.stop(second))


@real
async def test_restored_clones_get_their_own_address(tmp_path):
    # Two VMs from one snapshot start with the same state. Each must get its own tap, address, MAC and name.
    drv = new_driver(tmp_path / "work", snapshots=True)
    await drv.prepare()
    assert drv.stats()["snapshot_sizes_ready"] == 1, "the snapshot was not built"
    a, b = new_id(), new_id()
    try:
        phases = await asyncio.gather(drv.boot(a, 1, 128), drv.boot(b, 1, 128))
        assert all("restore" in p and "network" in p for p in phases), "the VMs were not restored from the snapshot"
        info_a, info_b = drv.net_info(a), drv.net_info(b)
        assert info_a["ip"] != info_b["ip"] and info_a["tap"] != info_b["tap"]
        assert await run(drv, a, "cat /sys/class/net/eth0/address") == info_a["mac"]
        assert await run(drv, b, "cat /sys/class/net/eth0/address") == info_b["mac"]
        assert await run(drv, a, "hostname") == a and await run(drv, b, "hostname") == b
        assert (await drv.exec(a, f"ping -c 2 -W 2 {info_b['ip']}", 15.0))["exit_code"] == 0
        assert (await drv.exec(b, f"ping -c 2 -W 2 {info_a['ip']}", 15.0))["exit_code"] == 0
    finally:
        await asyncio.gather(drv.stop(a), drv.stop(b))


@real
async def test_the_pool_runs_out_with_a_clear_error(tmp_path):
    from network import NetworkError
    small = NetConfig.from_env({**os.environ, "MICROVM_NET_POOL": "1"})
    base = make_real_driver(tmp_path / "work")
    pool = TapPool(small)
    drv = FirecrackerDriver(binary=base._binary, kernel=base._kernel, rootfs=base._rootfs, workdir=str(tmp_path / "work"),
                            boot_args=base._boot_args, ready_marker=base._ready_marker, ready_timeout=30.0, vsock=True, net=pool)
    a, b = new_id(), new_id()
    try:
        await drv.boot(a, 1, 128)
        with pytest.raises(NetworkError, match="POOL"):
            await drv.boot(b, 1, 128)
    finally:
        await asyncio.gather(drv.stop(a), drv.stop(b))
