"""Boots real Firecracker microVMs. Same contract as FakeDriver in main.py:

    await driver.boot(vm_id, vcpus, mem_mib)   returns when the VM is up, raises if it cannot be
    await driver.stop(vm_id)                   idempotent; removes EVERYTHING the VM created

Everything one VM owns lives in one work directory, named after its id:
    <workdir>/<id>.sock   the API socket      <workdir>/<id>.ext4   its private copy of the disk
    <workdir>/<id>.pid    the process id      <workdir>/<id>.log    the serial console (kept for debugging
                                                                    only if KEEP_LOGS is set)
    <workdir>/<id>.vsock  host side of the vsock device, only when vsock is on (used by exec)
    <workdir>/<id>.net    the index of the VM's tap in the pool, only when the network is on

With snapshots on, a VM of a known size is not booted. It is restored from a snapshot of a VM that has
already booted. The snapshots live in <workdir>/snapshots/<key>/. They are not VMs and have no id.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from network import NetConfig, TapPool, guest_script, info_for, interface_request, restore_override
from shellwire import ShellSession

log = logging.getLogger("microvm")

READY_MARKER = "login:"
AGENT_READY_MARKER = "microvm-ready"                      # what guest/agent.py prints when it listens
AGENT_PORT = 5000                                      # the guest agent listens here (guest/agent.c)
GUEST_CID = 3
EXEC_CONNECT_TIMEOUT = 5.0                             # least wait for the guest to accept a connection, in seconds
EXEC_REPLY_GRACE = 5.0                                 # wait for the answer: the command's timeout plus this
EXEC_REPLY_LIMIT = 16 << 20                            # one JSON line: two 1 MiB streams, up to 6x bigger once escaped                                          # any value above 2 will do: one VM per socket
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")     # a vm id becomes part of a file name: keep it boring


class DriverError(RuntimeError):
    pass


def parse_sizes(text: str) -> tuple[tuple[int, int], ...]:
    """'1x128,2x256' means 1 vcpu with 128 MiB and 2 vcpus with 256 MiB. An empty text means no snapshots."""
    sizes = []
    for item in filter(None, (part.strip() for part in text.split(","))):
        vcpus, _, mem = item.partition("x")
        if not (vcpus.isdigit() and mem.isdigit()):
            raise ValueError(f"bad snapshot size {item!r}: write <vcpus>x<mem_mib>, for example 1x128")
        sizes.append((int(vcpus), int(mem)))
    return tuple(sizes)


@dataclass
class Handle:
    proc: asyncio.subprocess.Process
    buffer: str = ""                                        # the last few KB the guest printed
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    reader: asyncio.Task | None = None


def guest_reset_hint(console: str, exit_code: int | None = None) -> str:
    """Firecracker exits with code 0 when the guest asks for a reset. A kernel panic does that with panic=1.
    On arm64 the console shows KVM_SYSTEM_EVENT. On x86 it does not, so exit code 0 counts too.
    Name the usual cause: an image without the agent."""
    if "KVM_SYSTEM_EVENT" not in console and exit_code != 0:
        return ""
    return (" | the guest restarted itself: the kernel panicked or init exited before the agent was ready. "
            "Check that MICROVM_ROOTFS is the agent image (it must contain /init and the agent), "
            "and start the service with MICROVM_KEEP_LOGS=1 to keep the guest's console.")


class FirecrackerDriver:
    def __init__(self, *, binary: str, kernel: str, rootfs: str, workdir: str,
                 boot_args: str = "keep_bootcon console=ttyS0 reboot=k panic=1",
                 socket_wait: float = 2.0, ready_timeout: float = 10.0, term_grace: float = 1.0,
                 wait_for: str = "console", disk_strategy: str = "copy", keep_logs: bool = False,
                 ready_marker: str = READY_MARKER, vsock: bool = False,
                 snapshot_sizes: tuple[tuple[int, int], ...] = (), restore_concurrency: int = 3,
                 restore_queue: int = 32, net: TapPool | None = None) -> None:
        if wait_for not in ("console", "started"):
            raise ValueError("wait_for must be 'console' or 'started'")
        if disk_strategy not in ("copy", "cp"):
            raise ValueError("disk_strategy must be 'copy' or 'cp'")
        self._binary, self._kernel, self._rootfs = binary, kernel, rootfs
        self._work = Path(workdir)
        self._boot_args = boot_args
        self._socket_wait, self._ready_timeout, self._term_grace = socket_wait, ready_timeout, term_grace
        self._wait_for, self._disk_strategy, self._keep_logs = wait_for, disk_strategy, keep_logs
        self._ready_marker = ready_marker
        self._vsock = vsock
        if snapshot_sizes and not vsock:
            raise ValueError("snapshots need vsock: the service finds out that a restored VM works by running a command")
        if restore_concurrency < 1 or restore_queue < 0:
            raise ValueError("restore_concurrency must be at least 1 and restore_queue at least 0")
        self._snapshot_sizes = snapshot_sizes                  # (vcpus, mem_mib) pairs that get a snapshot
        self._snapshots: dict[tuple[int, int], Path] = {}      # the sizes whose snapshot is ready
        self._restore_slots = asyncio.Semaphore(restore_concurrency)
        self._restore_concurrency = restore_concurrency
        self._restore_queue = restore_queue
        if net is not None and not vsock:
            raise ValueError("the network needs vsock: the host sets the address of the guest through its agent")
        self._net = net
        self._queued = 0                                       # restores that wait for a slot
        self._restoring = 0                                    # restores that hold a slot
        self._handles: dict[str, Handle] = {}
        self._work.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "FirecrackerDriver":
        env = os.environ
        net = None
        if env.get("MICROVM_NET") == "1":
            net = TapPool(NetConfig.from_env(env))
            net.check_host()
            net.adopt(Path(env.get("MICROVM_WORKDIR", "/tmp/microvm")))      # taps of VMs that an earlier service left behind
        return cls(
            binary=env.get("FIRECRACKER_BIN", "firecracker"),
            kernel=env["MICROVM_KERNEL"],
            rootfs=env["MICROVM_ROOTFS"],
            workdir=env.get("MICROVM_WORKDIR", "/tmp/microvm"),
            ready_timeout=float(env.get("MICROVM_READY_TIMEOUT", "10")),
            wait_for=env.get("MICROVM_WAIT_FOR", "console"),
            disk_strategy=env.get("MICROVM_DISK", "copy"),
            keep_logs=env.get("MICROVM_KEEP_LOGS") == "1",
            boot_args=env.get("MICROVM_BOOT_ARGS", "keep_bootcon console=ttyS0 reboot=k panic=1"),
            # An image with the agent (it needs vsock) prints AGENT_READY_MARKER. Only a plain image prints "login:".
            ready_marker=env.get("MICROVM_READY_MARKER", AGENT_READY_MARKER if env.get("MICROVM_VSOCK") == "1" else READY_MARKER),
            vsock=env.get("MICROVM_VSOCK") == "1",
            snapshot_sizes=parse_sizes(env.get("MICROVM_SNAPSHOT_SIZES", "")),
            restore_concurrency=int(env.get("MICROVM_RESTORE_CONCURRENCY", "3")),
            restore_queue=int(env.get("MICROVM_RESTORE_QUEUE", "32")),
            net=net,
        )


    def _check(self, vm_id: str) -> None:
        if not ID_PATTERN.match(vm_id):
            raise DriverError(f"invalid vm id {vm_id!r}")

    def _path(self, vm_id: str, ext: str) -> Path:
        return self._work / f"{vm_id}.{ext}"

    def _pidfile(self, vm_id: str) -> Path:
        return self._path(vm_id, "pid")


    async def boot(self, vm_id: str, vcpus: int = 1, mem_mib: int = 128) -> dict[str, float]:
        """Returns how long each phase took, in milliseconds. Raises DriverError on any failure.
        On failure it does NOT clean up: the service always calls stop() after a failed boot.
        A size with a ready snapshot is restored. Any other size boots from the kernel."""
        self._check(vm_id)
        snapshot = self._snapshots.get((vcpus, mem_mib))
        if snapshot is not None:
            return await self._restore(vm_id, snapshot)
        return await self._cold_boot(vm_id, vcpus, mem_mib)

    async def _cold_boot(self, vm_id: str, vcpus: int, mem_mib: int, configure_net: bool = True) -> dict[str, float]:
        phases: dict[str, float] = {}
        t = time.perf_counter()

        def lap(name: str) -> None:
            nonlocal t
            now = time.perf_counter()
            phases[name] = round((now - t) * 1000, 2)
            t = now

        sock = self._path(vm_id, "sock")
        disk = self._path(vm_id, "ext4")

        await self._copy_disk(disk)
        lap("copy_disk")

        handle = await self._spawn(vm_id)
        lap("spawn")

        await self._wait_for_socket(sock, handle)
        lap("socket")

        # Order matters only in that InstanceStart is last. Each call answers 204 on success.
        await self._put(sock, "/machine-config", {"vcpu_count": vcpus, "mem_size_mib": mem_mib}, handle)
        await self._put(sock, "/boot-source", {"kernel_image_path": self._kernel, "boot_args": self._boot_args}, handle)
        await self._put(sock, "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": str(disk),
                                                 "is_root_device": True, "is_read_only": False}, handle)
        if self._vsock:
            await self._put(sock, "/vsock", {"guest_cid": GUEST_CID, "uds_path": str(self._path(vm_id, "vsock"))}, handle)
        index = self._take_tap(vm_id)
        if index is not None:
            await self._put(sock, "/network-interfaces/eth0", interface_request(self._net.config, index), handle)
        lap("configure")
        await self._put(sock, "/actions", {"action_type": "InstanceStart"}, handle)
        lap("instance_start")

        if self._wait_for == "console":
            await self._wait_for_ready(handle)
            lap("guest_ready")
            if index is not None and configure_net:
                await self._configure_network(vm_id, index)
                lap("network")
        return phases

    def _net_key(self, vm_id: str) -> str:
        return str(self._path(vm_id, "net"))

    def _take_tap(self, vm_id: str) -> int | None:
        """Give the VM a tap and write its index to a file, so that a new service finds it. None when the network is off."""
        if self._net is None:
            return None
        index = self._net.take(self._net_key(vm_id))
        self._path(vm_id, "net").write_text(str(index))
        return index

    async def _configure_network(self, vm_id: str, index: int) -> None:
        """Set the address, the route, DNS and the name inside the guest, through its agent."""
        result = await self.exec(vm_id, guest_script(self._net.config, index, vm_id), 10.0)
        if result.get("exit_code") != 0 or result.get("timed_out"):
            detail = (result.get("stderr") or result.get("stdout") or "no output").strip()[:300]
            raise DriverError(f"setting the guest network failed: {detail}. Does the image have `ip`? Alpine does")

    def net_info(self, vm_id: str) -> dict | None:
        """The address of the VM, or None when the network is off or the VM has no tap."""
        if self._net is None:
            return None
        index = self._net.index_of(self._net_key(vm_id))
        return None if index is None else info_for(self._net.config, index).as_dict()

    async def _spawn(self, vm_id: str) -> Handle:
        """Start a Firecracker process for this VM. It has no VM yet: the API socket takes the configuration."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self._binary, "--api-sock", str(self._path(vm_id, "sock")),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True)                 # own session: our Ctrl-C does not reach it
        except OSError as exc:
            raise DriverError(f"cannot start {self._binary}: {exc}") from exc
        handle = Handle(proc)
        self._handles[vm_id] = handle
        self._pidfile(vm_id).write_text(str(proc.pid))
        handle.reader = asyncio.create_task(self._read_console(vm_id, handle))
        return handle

    async def _copy_disk(self, disk: Path, source: str | None = None) -> None:
        source = source or self._rootfs
        if self._disk_strategy == "cp":
            proc = await asyncio.create_subprocess_exec(
                "cp", "--sparse=always", source, str(disk),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise DriverError(f"copying the disk failed: {err.decode(errors='replace').strip()}")
        else:
            try:
                await asyncio.to_thread(shutil.copyfile, source, disk)   # off the event loop
            except OSError as exc:
                raise DriverError(f"copying the disk failed: {exc}") from exc

    async def _read_console(self, vm_id: str, handle: Handle) -> None:
        """Drain the process output for its whole life. If nobody reads the pipe, the process
        eventually blocks on a full pipe, so this must never stop early."""
        log = open(self._path(vm_id, "log"), "ab") if self._keep_logs else None
        try:
            assert handle.proc.stdout is not None
            while chunk := await handle.proc.stdout.read(4096):
                text = chunk.decode(errors="replace")
                if log:
                    log.write(chunk)
                    log.flush()
                # Output can arrive in pieces of any size (even one character), so a marker can be
                # split across reads. Search a rolling buffer, never a single chunk.
                handle.buffer = (handle.buffer + text)[-8192:]
                if self._ready_marker in handle.buffer:
                    handle.ready.set()
        finally:
            if log:
                log.close()

    def _tail(self, handle: Handle) -> str:
        lines = [line.strip() for line in handle.buffer.replace("\r", "\n").splitlines() if line.strip()][-6:]
        return " | ".join(lines)

    async def _wait_for_socket(self, sock: Path, handle: Handle) -> None:
        deadline = time.monotonic() + self._socket_wait
        while time.monotonic() < deadline:
            if sock.exists():
                return
            if handle.proc.returncode is not None:      # died before it made the socket: fail now
                await asyncio.sleep(0.02)               # let the reader collect its last words
                raise DriverError(f"firecracker exited with code {handle.proc.returncode}: {self._tail(handle)}")
            await asyncio.sleep(0.005)
        raise DriverError(f"the API socket never appeared within {self._socket_wait}s: {self._tail(handle)}")

    async def _put(self, sock: Path, path: str, body: dict, handle: Handle) -> None:
        await self._request(sock, "PUT", path, body, handle)

    async def _request(self, sock: Path, method: str, path: str, body: dict, handle: Handle) -> None:
        raw = json.dumps(body).encode()
        request = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n").encode() + raw
        deadline = time.monotonic() + self._socket_wait
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(str(sock))
                break
            except ConnectionRefusedError as exc:
                # The file exists after bind(). It accepts connections only after listen(). Wait for it.
                if time.monotonic() > deadline:
                    raise DriverError(f"cannot reach the API socket for {method} {path}: {exc}") from exc
                await asyncio.sleep(0.005)
            except OSError as exc:
                raise DriverError(f"cannot reach the API socket for {method} {path}: {exc}") from exc
        try:
            writer.write(request)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            status = int(lines[0].split(" ", 2)[1])
            length = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            payload = await reader.readexactly(length) if length else b""
        except (asyncio.IncompleteReadError, ConnectionError, ValueError) as exc:
            raise DriverError(f"bad answer to {method} {path}: {exc!r}") from exc
        finally:
            writer.close()
        if not 200 <= status < 300:
            try:
                message = json.loads(payload).get("fault_message", payload.decode())
            except ValueError:
                message = payload.decode(errors="replace")
            raise DriverError(f"{method} {path} returned {status}: {message}")

    async def _wait_for_ready(self, handle: Handle) -> None:
        exited = asyncio.create_task(handle.proc.wait())
        ready = asyncio.create_task(handle.ready.wait())
        try:
            done, _ = await asyncio.wait({exited, ready}, timeout=self._ready_timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (exited, ready):
                task.cancel()
        if ready in done:
            return
        if exited in done:
            raise DriverError(f"firecracker exited with code {handle.proc.returncode} during boot: {self._tail(handle)}"
                              + guest_reset_hint(handle.buffer, handle.proc.returncode))
        raise DriverError(f"guest never printed {self._ready_marker!r} within {self._ready_timeout}s: {self._tail(handle)}")

    # A snapshot is the saved state of a VM that has booted and has its agent running: CPU state,
    # memory and disk. A restore starts a new Firecracker process, loads that state, and the VM
    # continues where it was paused. The kernel boot and /init do not run again.

    async def prepare(self) -> None:
        """Make the snapshot of each size ready. A size that fails is logged and then boots from the kernel."""
        for vcpus, mem_mib in self._snapshot_sizes:
            try:
                self._snapshots[(vcpus, mem_mib)] = await self._ensure_snapshot(vcpus, mem_mib)
                log.info("snapshot ready for %d vcpus, %d MiB", vcpus, mem_mib)
            except Exception as exc:
                log.warning("no snapshot for %d vcpus, %d MiB. These VMs boot from the kernel. Reason: %s",
                            vcpus, mem_mib, exc)

    def stats(self) -> dict:
        """What the dashboard shows about restores."""
        return {"restore_queue_depth": self._queued, "restores_running": self._restoring,
                "restore_queue_limit": self._restore_queue, "snapshot_sizes_ready": len(self._snapshots),
                "snapshot_sizes_wanted": len(self._snapshot_sizes),
                **({"taps_in_use": self._net.in_use(), "taps_total": self._net.config.pool_size} if self._net else {})}

    def max_boots(self, vcpus: int, mem_mib: int) -> int | None:
        """The most VMs that may be starting at one time. More would wait so long in the restore queue that they
        time out, so the service refuses them with 503 before it stores anything. None: this size has no limit,
        because a VM that boots from the kernel does not wait for a restore slot.
        The service counts the boots it has accepted. The driver cannot: its own counter moves only when
        a boot task reaches the queue, and a burst of requests is accepted before that happens."""
        if (vcpus, mem_mib) in self._snapshots:
            return self._restore_concurrency + self._restore_queue
        return None

    async def _ensure_snapshot(self, vcpus: int, mem_mib: int) -> Path:
        folder = self._work / "snapshots" / await self._snapshot_key(vcpus, mem_mib)
        if (folder / "ready").exists():
            await asyncio.to_thread(self._read_file, folder / "mem")     # put the memory file in the page cache
            return folder
        longest = len(str(folder / "b.vsock"))
        if longest > 100:                                                # the limit for a unix socket path is 107
            raise DriverError(f"the work folder path is too long for a socket ({longest} characters, limit 107). "
                              "Use a shorter MICROVM_WORKDIR")
        shutil.rmtree(folder, ignore_errors=True)                        # a build that did not finish
        folder.mkdir(parents=True)
        try:
            await self._build_snapshot(folder, vcpus, mem_mib)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        (folder / "ready").write_text("ready")                           # written last: no marker, no snapshot
        return folder

    async def _snapshot_key(self, vcpus: int, mem_mib: int) -> str:
        """Everything that changes what a snapshot contains. If one of these changes, the snapshot is built again."""
        try:
            proc = await asyncio.create_subprocess_exec(self._binary, "--version", stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
            out, _ = await proc.communicate()
        except OSError as exc:
            raise DriverError(f"cannot start {self._binary}: {exc}") from exc
        version = out.decode(errors="replace").splitlines()[0] if out.strip() else ""

        def stamp(path: str) -> list:
            info = os.stat(path)
            return [path, info.st_size, info.st_mtime_ns]

        material = json.dumps([version, stamp(self._kernel), stamp(self._rootfs), self._boot_args,
                               self._ready_marker, vcpus, mem_mib, self._net is not None])
        return hashlib.sha256(material.encode()).hexdigest()[:8]

    async def _build_snapshot(self, folder: Path, vcpus: int, mem_mib: int) -> None:
        """Boot one VM in the snapshot folder, wait for its agent, pause it and save it."""
        builder = FirecrackerDriver(binary=self._binary, kernel=self._kernel, rootfs=self._rootfs,
                                    workdir=str(folder), boot_args=self._boot_args, socket_wait=self._socket_wait,
                                    ready_timeout=max(self._ready_timeout, 30.0), ready_marker=self._ready_marker,
                                    disk_strategy=self._disk_strategy, vsock=True, net=self._net)
        try:
            await builder._cold_boot("b", vcpus, mem_mib, configure_net=False)      # each clone gets its own address when it starts
            try:
                await builder.exec("b", "true", 10.0)
            except DriverError as exc:
                raise DriverError("the guest agent does not answer, so a snapshot is no use. "
                                  f"Is MICROVM_ROOTFS the agent image? {exc}") from exc
            sock = folder / "b.sock"
            await builder._request(sock, "PATCH", "/vm", {"state": "Paused"}, None)
            await builder._request(sock, "PUT", "/snapshot/create", {
                "snapshot_type": "Full", "snapshot_path": str(folder / "state"), "mem_file_path": str(folder / "mem")}, None)
            await builder._copy_disk(folder / "disk.base", source=str(folder / "b.ext4"))      # sparse with MICROVM_DISK=cp
        finally:
            await builder.stop("b")                                   # removes every file named b.*
        # The snapshot remembers the disk path <folder>/b.ext4. Loading needs a file there. The file is the base disk.
        os.link(folder / "disk.base", folder / "b.ext4")

    @staticmethod
    def _read_file(path: Path) -> None:
        with open(path, "rb") as f:
            while f.read(1 << 20):
                pass

    async def _restore(self, vm_id: str, folder: Path) -> dict[str, float]:
        phases: dict[str, float] = {}
        t = time.perf_counter()

        def lap(name: str) -> None:
            nonlocal t
            now = time.perf_counter()
            phases[name] = round((now - t) * 1000, 2)
            t = now

        # Many restores at the same time are slower than the same restores one after the other. Wait for a slot.
        self._queued += 1
        try:
            await self._restore_slots.acquire()
        finally:
            self._queued -= 1
        self._restoring += 1
        try:
            lap("queue")
            sock, disk = self._path(vm_id, "sock"), self._path(vm_id, "ext4")
            await self._copy_disk(disk, source=str(folder / "disk.base"))
            lap("copy_disk")
            handle = await self._spawn(vm_id)
            lap("spawn")
            await self._wait_for_socket(sock, handle)
            lap("socket")
            # Load the VM paused, give it its own disk, vsock path and tap, then resume it.
            index = self._take_tap(vm_id)
            body = {
                "snapshot_path": str(folder / "state"),
                "mem_backend": {"backend_path": str(folder / "mem"), "backend_type": "File"},
                "vsock_override": {"uds_path": str(self._path(vm_id, "vsock"))},
                "resume_vm": False}
            if index is not None:
                body["network_overrides"] = restore_override(self._net.config, index)
            await self._request(sock, "PUT", "/snapshot/load", body, handle)
            await self._request(sock, "PATCH", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": str(disk)}, handle)
            await self._request(sock, "PATCH", "/vm", {"state": "Resumed"}, handle)
            lap("restore")
            await self._wait_for_agent(vm_id, handle)
            lap("guest_ready")
            if index is not None:
                await self._configure_network(vm_id, index)
                lap("network")
        finally:
            self._restoring -= 1
            self._restore_slots.release()
        return phases

    async def _wait_for_agent(self, vm_id: str, handle: Handle) -> None:
        """A restored VM prints nothing at the console. It is ready when its agent answers a command."""
        deadline = time.monotonic() + self._ready_timeout
        while True:
            if handle.proc.returncode is not None:
                raise DriverError(f"firecracker exited with code {handle.proc.returncode} during restore: {self._tail(handle)}")
            try:
                await self.exec(vm_id, "true", 5.0)
                return
            except DriverError as exc:
                if time.monotonic() > deadline:
                    raise DriverError(f"the restored guest did not answer within {self._ready_timeout}s: {exc}") from exc
                await asyncio.sleep(0.005)


    async def stop(self, vm_id: str) -> None:
        """Idempotent. Works for a VM this driver started AND for one a previous (dead) service
        started, because it falls back to the pid file and, failing that, a search of /proc."""
        self._check(vm_id)
        handle = self._handles.pop(vm_id, None)
        if handle is not None:
            await self._kill_process(handle.proc)
            if handle.reader:
                try:
                    await asyncio.wait_for(handle.reader, 1.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    handle.reader.cancel()
        else:
            await self._kill_orphan(vm_id)
        for ext in ("sock", "ext4", "pid", "net") + (() if self._keep_logs else ("log",)):
            self._path(vm_id, ext).unlink(missing_ok=True)
        if self._net is not None:
            self._net.give_back(self._net_key(vm_id))                  # the tap is free again
        for leftover in self._work.glob(f"{vm_id}.vsock*"):      # the device also makes <id>.vsock_<port> files
            leftover.unlink(missing_ok=True)

    # The reconciler uses these two methods. They look at the host. They do not change it.

    async def alive_ids(self) -> set[str]:
        """The ids of the VMs that have a live Firecracker process right now."""
        return await asyncio.to_thread(self._alive_ids)

    async def known_ids(self) -> set[str]:
        """The ids that have a live process or leave a file in the work folder. The work folder
        belongs to the driver. Log files are not counted: a kept log is not a leak."""
        return await asyncio.to_thread(self._known_ids)

    def _alive_ids(self) -> set[str]:
        ids = {vm_id for vm_id, handle in list(self._handles.items()) if handle.proc.returncode is None}
        if sys.platform != "linux":
            return ids
        prefix = str(self._work) + "/"
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue                                    # the process ended while we looked
            for arg in argv:
                text = arg.decode(errors="replace")
                if text.startswith(prefix) and text.endswith(".sock"):
                    vm_id = text[len(prefix):-len(".sock")]
                    if ID_PATTERN.match(vm_id) and not self._zombie(int(entry.name)):
                        ids.add(vm_id)
        return ids

    def _known_ids(self) -> set[str]:
        ids = self._alive_ids()
        for file in self._work.iterdir():
            stem, _, ext = file.name.partition(".")
            if (ext in ("sock", "ext4", "pid", "net") or ext.startswith("vsock")) and ID_PATTERN.match(stem):
                ids.add(stem)
        return ids


    async def _connect_agent(self, vm_id: str, wait: float):
        """Open a connection to the guest agent. Returns (reader, writer). The caller sends the first line.
        Firecracker shows the guest's vsock device as a unix socket on the host: connect to it and name the
        agent's port with `CONNECT <port>`. A VM that was just restored can be slow when many VMs start work at
        once, so `wait` sets how long we wait for the guest to accept."""
        self._check(vm_id)
        path = self._path(vm_id, "vsock")
        if not path.exists():
            raise DriverError("this VM has no vsock device (start the service with MICROVM_VSOCK=1)")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(path), limit=EXEC_REPLY_LIMIT), EXEC_CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as exc:
            raise DriverError(f"cannot reach the vsock socket: {exc!r}") from exc
        try:
            writer.write(f"CONNECT {AGENT_PORT}\n".encode())
            await writer.drain()
            accept_limit = max(EXEC_CONNECT_TIMEOUT, wait)
            try:
                answer = await asyncio.wait_for(reader.readline(), accept_limit)
            except asyncio.TimeoutError:
                raise DriverError(f"the guest did not accept the connection within {accept_limit:g}s") from None
            if not answer.startswith(b"OK"):
                raise DriverError(f"the guest agent did not accept the connection: {answer!r}")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def exec(self, vm_id: str, cmd: str, timeout: float = 10.0) -> dict:
        """Run `sh -c cmd` inside the guest. Returns exit_code, stdout, stderr, timed_out, duration_ms.
        One JSON line goes to the agent and one JSON line comes back."""
        started = time.perf_counter()
        reader, writer = await self._connect_agent(vm_id, timeout)
        try:
            writer.write(json.dumps({"cmd": cmd, "timeout": timeout}).encode() + b"\n")
            await writer.drain()
            try:
                line = await asyncio.wait_for(reader.readline(), timeout + EXEC_REPLY_GRACE)
            except asyncio.TimeoutError:
                raise DriverError(f"the guest gave no answer within {timeout + EXEC_REPLY_GRACE:g}s") from None
            if not line:
                raise DriverError("the guest agent closed the connection without answering")
            result = json.loads(line)
        except (asyncio.TimeoutError, ConnectionError, ValueError) as exc:     # ValueError covers bad JSON and an oversized line
            raise DriverError(f"exec failed: {exc!r}") from exc
        finally:
            writer.close()
        result["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return result

    async def shell(self, vm_id: str, cols: int = 80, rows: int = 24) -> ShellSession:
        """Start a shell on a pseudo-terminal in the guest. The caller must close the session."""
        reader, writer = await self._connect_agent(vm_id, EXEC_CONNECT_TIMEOUT)
        try:
            writer.write(json.dumps({"shell": {"cols": cols, "rows": rows}}).encode() + b"\n")
            await writer.drain()
            # The agent reads our first line with a buffered reader. Send nothing else until it answers.
            answer = await asyncio.wait_for(reader.readline(), EXEC_CONNECT_TIMEOUT)
            reply = json.loads(answer or b"{}")
            if reply.get("shell") != "ok":
                why = reply.get("error") or ("no answer: is the agent image new enough? Rebuild it with guest/build.sh"
                                             if not answer else repr(answer))
                raise DriverError(f"the guest agent did not start a shell: {why}")
        except (asyncio.TimeoutError, ConnectionError, ValueError) as exc:
            writer.close()
            raise DriverError(f"shell failed: {exc!r}") from exc
        except BaseException:
            writer.close()
            raise
        return ShellSession(reader, writer)

    async def _kill_process(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        for sig, wait in ((signal.SIGTERM, self._term_grace), (signal.SIGKILL, 5.0)):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                break
            try:
                await asyncio.wait_for(proc.wait(), wait)
                break
            except asyncio.TimeoutError:
                continue

    async def _kill_orphan(self, vm_id: str) -> None:
        """The process belongs to nobody we hold a handle for. Be sure it is OURS before killing."""
        for pid in self._orphan_pids(vm_id):
            for sig, wait in ((signal.SIGTERM, self._term_grace), (signal.SIGKILL, 5.0)):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    break
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline and self._is_ours(pid, vm_id):
                    await asyncio.sleep(0.02)
                if not self._is_ours(pid, vm_id):
                    break

    def _orphan_pids(self, vm_id: str) -> list[int]:
        pids: set[int] = set()
        try:
            pids.add(int(self._pidfile(vm_id).read_text().strip()))
        except (OSError, ValueError):
            pass
        if sys.platform == "linux":                         # the pid file may never have been written
            for entry in Path("/proc").iterdir():
                if entry.name.isdigit() and self._is_ours(int(entry.name), vm_id):
                    pids.add(int(entry.name))
        return [pid for pid in pids if self._is_ours(pid, vm_id)]

    def _is_ours(self, pid: int, vm_id: str) -> bool:
        """True only if this pid is a process whose command line names THIS vm's socket. A stale pid
        file can point at an unrelated program that reused the number: never kill that one."""
        try:
            if sys.platform == "linux":
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            else:
                import subprocess
                out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
                argv = out.strip().encode().split(b" ")
        except OSError:
            return False
        if sys.platform == "linux" and self._zombie(pid):
            return False
        return str(self._path(vm_id, "sock")).encode() in argv

    @staticmethod
    def _zombie(pid: int) -> bool:
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except (OSError, IndexError):
            return False
