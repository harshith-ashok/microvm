"""Tests for the network code that need no root and no VM:
the addresses, the tap pool, the script for the guest, the firewall rules, and the tap bookkeeping of the real driver."""
import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path

import main
import pytest
from firecracker_driver import FirecrackerDriver
from network import (NetConfig, NetworkError, TapPool, guest_script, hostname_for, info_for, interface_request,
                     restore_override)

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "net" / "setup.sh"

pytestmark = pytest.mark.anyio


def test_addresses_follow_from_the_index():
    config = NetConfig()
    assert config.gateway == "10.20.0.1"
    assert config.ip(0) == "10.20.0.10" and config.ip(5) == "10.20.0.15"
    assert config.tap(7) == "mvmtap7"
    assert config.mac(0) == "02:fc:00:00:00:00" and config.mac(258) == "02:fc:00:00:01:02"


def test_every_tap_has_its_own_address_and_mac():
    config = NetConfig(pool_size=200)
    ips = {config.ip(i) for i in range(200)}
    macs = {config.mac(i) for i in range(200)}
    taps = {config.tap(i) for i in range(200)}
    assert len(ips) == len(macs) == len(taps) == 200
    assert config.gateway not in ips and "10.20.0.255" not in ips


def test_the_pool_must_fit_the_subnet():
    NetConfig(pool_size=245)                                       # .10 to .254 is the whole room of a /24
    with pytest.raises(NetworkError):
        NetConfig(pool_size=246)
    with pytest.raises(NetworkError):
        NetConfig(subnet="10.20.0.0/26", pool_size=54)
    NetConfig(subnet="10.20.0.0/26", pool_size=53)
    with pytest.raises(NetworkError):
        NetConfig(pool_size=0)


def test_a_bad_dns_server_is_refused_at_once():
    with pytest.raises(ValueError):
        NetConfig(dns=("not-an-address",))


def test_settings_come_from_the_environment():
    config = NetConfig.from_env({"MICROVM_NET_BRIDGE": "br9", "MICROVM_NET_POOL": "8", "MICROVM_NET_SUBNET": "10.30.0.0/24",
                                 "MICROVM_NET_DNS": "9.9.9.9"})
    assert (config.bridge, config.pool_size, config.gateway, config.dns) == ("br9", 8, "10.30.0.1", ("9.9.9.9",))


def test_the_pool_gives_the_lowest_free_tap_and_takes_it_back():
    pool = TapPool(NetConfig(pool_size=3))
    assert [pool.take("a"), pool.take("b"), pool.take("c")] == [0, 1, 2]
    assert pool.take("a") == 0                                     # the same VM asks again: the same tap
    pool.give_back("b")
    assert pool.take("d") == 1 and pool.in_use() == 3


def test_a_full_pool_says_what_to_do():
    pool = TapPool(NetConfig(pool_size=1))
    pool.take("a")
    with pytest.raises(NetworkError, match="POOL"):
        pool.take("b")


def test_a_new_pool_reads_back_what_an_old_service_left(tmp_path):
    (tmp_path / "x.net").write_text("2")
    (tmp_path / "y.net").write_text("0")
    (tmp_path / "bad.net").write_text("not a number")
    (tmp_path / "far.net").write_text("99")                        # outside the pool
    (tmp_path / "same.net").write_text("2")                        # the same tap as x: the second claim is ignored
    pool = TapPool(NetConfig(pool_size=4))
    pool.adopt(tmp_path)
    assert pool.in_use() == 2
    assert pool.take("z") == 1                                     # 0 and 2 are taken


def test_the_host_check_names_the_fix():
    with pytest.raises(NetworkError, match="sudo net/setup.sh"):
        TapPool(NetConfig(bridge="mvmnone9")).check_host()
    with pytest.raises(NetworkError, match="taps are missing"):
        TapPool(NetConfig(bridge="lo", tap_prefix="mvmnone", pool_size=2)).check_host()    # lo exists, the taps do not


def test_firecracker_gets_the_tap_and_the_mac():
    config = NetConfig()
    assert interface_request(config, 3) == {"iface_id": "eth0", "host_dev_name": "mvmtap3", "guest_mac": "02:fc:00:00:00:03"}
    assert restore_override(config, 3) == [{"iface_id": "eth0", "host_dev_name": "mvmtap3"}]


def test_net_info_shows_the_address():
    info = info_for(NetConfig(dns=("9.9.9.9",)), 1).as_dict()
    assert info == {"ip": "10.20.0.11", "mac": "02:fc:00:00:00:01", "gateway": "10.20.0.1", "tap": "mvmtap1", "dns": ["9.9.9.9"]}


@pytest.mark.parametrize("vm_id, name", [("a1b2c3d4e5f6", "a1b2c3d4e5f6"), ("My_VM.Test", "my-vm-test"), ("___", "vm"), ("x" * 90, "x" * 63)])
def test_host_names_are_made_safe(vm_id, name):
    assert hostname_for(vm_id) == name


def test_the_guest_script_sets_everything():
    script = guest_script(NetConfig(), 4, "abc123")
    for needle in ("address 02:fc:00:00:00:04", "addr add 10.20.0.14/24 dev eth0", "default via 10.20.0.1",
                   "nameserver 1.1.1.1", "nameserver 8.8.8.8", "hostname abc123"):
        assert needle in script, needle


def test_the_guest_script_is_valid_shell_and_cannot_be_hijacked_by_the_id():
    script = guest_script(NetConfig(), 0, "x; touch /tmp/pwned")
    assert "touch" not in script.replace("x-touch-tmp-pwned", "")      # the id became a safe name
    assert subprocess.run(["sh", "-n"], input=script, text=True, capture_output=True).returncode == 0


def test_the_guest_script_runs_the_right_commands_in_order(tmp_path):
    # Run the script with stand-ins for `ip` and `hostname`, and with /etc moved into the test folder.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    for tool in ("ip", "hostname"):
        (bin_dir / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> {log}\n')
        (bin_dir / tool).chmod(0o755)
    etc = tmp_path / "etc"
    etc.mkdir()
    script = guest_script(NetConfig(), 2, "vm2").replace("/etc/", f"{etc}/")
    done = subprocess.run(["sh", "-c", script], env={"PATH": f"{bin_dir}:/bin:/usr/bin"}, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    wanted = ["ip link set dev eth0 down", "ip link set dev eth0 address 02:fc:00:00:00:02", "ip addr flush dev eth0",
              "ip addr add 10.20.0.12/24 dev eth0", "ip link set dev eth0 up", "ip route add default via 10.20.0.1 dev eth0"]
    positions = [calls.index(call) for call in wanted]
    assert positions == sorted(positions)                           # the order matters: no address on a running link, no route before it
    assert (etc / "resolv.conf").read_text() == "nameserver 1.1.1.1\nnameserver 8.8.8.8\n"
    assert (etc / "hostname").read_text() == "vm2\n"


def rules(**env) -> str:
    done = subprocess.run(["bash", str(SETUP), "--print-rules"], capture_output=True, text=True, env={**os.environ, **env})
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_rules_follow_the_settings():
    text = rules(BRIDGE="br7", SUBNET="10.55.0.0/24")
    assert 'iifname "br7"' in text and "10.55.0.0/24" in text and "mvmbr0" not in text and "10.20.0.0" not in text


@pytest.mark.skipif(shutil.which("nft") is None, reason="nft is not installed")
def test_nft_accepts_the_rules():
    path = Path(os.environ.get("TMPDIR", "/tmp")) / f"microvm-rules-{os.getpid()}.nft"
    path.write_text(rules())
    try:
        done = subprocess.run(["nft", "-c", "-f", str(path)], capture_output=True, text=True)
    finally:
        path.unlink(missing_ok=True)
    if "Operation not permitted" in done.stderr:
        pytest.skip("nft needs root to check the rules")
    assert done.returncode == 0, done.stderr


def line_of(text: str, needle: str) -> int:
    lines = [i for i, line in enumerate(text.splitlines()) if needle in line and not line.strip().startswith("#")]
    assert lines, f"no rule with {needle!r}"
    return lines[0]


def test_the_rules_keep_a_guest_away_from_the_host_and_the_lan():
    text = rules()
    # The host: a guest may ping the gateway and nothing else.
    assert line_of(text, 'icmp type echo-request accept') < line_of(text, 'iifname "mvmbr0" drop')
    # Order in the forward chain. An earlier rule wins, so a swap changes what a guest can reach.
    between_vms = line_of(text, 'iifname "mvmbr0" oifname "mvmbr0" accept')
    lan = line_of(text, "192.168.0.0/16")
    internet = [i for i, l in enumerate(text.splitlines()) if l.strip() == 'iifname "mvmbr0" accept'][0]
    assert between_vms < lan < internet
    assert line_of(text, "ct state established,related accept") < line_of(text, 'oifname "mvmbr0" drop')
    for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "127.0.0.0/8"):
        assert private in text
    assert "masquerade" in text and "nfproto ipv6 drop" in text and "saddr != 10.20.0.0/24 drop" in text


def test_the_script_checks_its_user():
    done = subprocess.run(["bash", "-c", f"unset SUDO_USER OWNER; bash {SETUP}"], capture_output=True, text=True)
    assert done.returncode == 1 and ("run with sudo" in done.stdout or os.getuid() == 0)


def make_driver(tmp_path, pool) -> FirecrackerDriver:
    return FirecrackerDriver(binary="/nonexistent", kernel="/nonexistent", rootfs="/nonexistent", workdir=str(tmp_path / "work"),
                             vsock=True, net=pool)


def test_the_network_needs_vsock(tmp_path):
    with pytest.raises(ValueError, match="vsock"):
        FirecrackerDriver(binary="x", kernel="x", rootfs="x", workdir=str(tmp_path), net=TapPool(NetConfig()))


async def test_the_driver_gives_a_tap_and_takes_it_back(tmp_path):
    drv = make_driver(tmp_path, TapPool(NetConfig(pool_size=4)))
    assert drv.net_info("a1") is None
    assert drv._take_tap("a1") == 0 and drv._take_tap("b2") == 1
    assert drv.net_info("b2")["ip"] == "10.20.0.11"
    assert (tmp_path / "work" / "b2.net").read_text() == "1"
    assert {"a1", "b2"} <= await drv.known_ids()                   # the reconciler sees a VM that has only a tap file
    await drv.stop("a1")
    assert drv.net_info("a1") is None and not (tmp_path / "work" / "a1.net").exists()
    assert drv._take_tap("c3") == 0                                 # the tap of a1 is free again
    assert drv.stats()["taps_in_use"] == 2


async def test_a_new_service_stops_a_vm_of_the_old_one_and_frees_its_tap(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "old1.net").write_text("2")
    pool = TapPool(NetConfig(pool_size=4))
    pool.adopt(work)
    drv = make_driver(tmp_path, pool)
    assert drv.net_info("old1")["tap"] == "mvmtap2"
    await drv.stop("old1")
    assert pool.in_use() == 0 and not (work / "old1.net").exists()


async def test_the_api_shows_the_address_of_a_running_vm(env, monkeypatch):
    info = {"ip": "10.20.0.10", "mac": "02:fc:00:00:00:00", "gateway": "10.20.0.1", "tap": "mvmtap0", "dns": []}
    monkeypatch.setattr(env.driver, "net_info", lambda vm_id: info, raising=False)
    created = await env.client.post("/vms", {}, key="net-1")
    assert created.status_code == 201 and created.json()["net"] == info
    vm_id = created.json()["id"]
    assert (await env.client.get(f"/vms/{vm_id}")).json()["net"] == info
    assert (await env.client.get("/vms")).json()["vms"][0]["net"] == info
    assert (await env.client.post("/vms", {}, key="net-1")).json()["net"] == info          # a replay shows it too
    await env.client.delete(f"/vms/{vm_id}")
    assert "net" not in (await env.client.get(f"/vms/{vm_id}")).json()                       # a stopped VM has no address


async def test_without_the_network_the_api_has_no_net_field(env):
    created = await env.client.post("/vms", {}, key="net-2")
    assert "net" not in created.json()


def test_a_tap_with_a_process_attached_is_busy(tmp_path):
    from test_network_vms import CONFIG, busy_taps
    for index, carrier in ((0, "0"), (1, "1"), (2, "1"), (3, "0")):
        folder = tmp_path / CONFIG.tap(index)
        folder.mkdir()
        (folder / "carrier").write_text(carrier + "\n")
    assert busy_taps(str(tmp_path)) == [CONFIG.tap(1), CONFIG.tap(2)]


def test_missing_taps_are_not_busy(tmp_path):
    from test_network_vms import busy_taps
    assert busy_taps(str(tmp_path)) == []
