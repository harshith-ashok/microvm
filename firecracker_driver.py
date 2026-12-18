"""Boots real Firecracker microVMs. Same contract as FakeDriver in main.py:

    await driver.boot(vm_id, vcpus, mem_mib)   returns when the VM is up, raises if it cannot be
    await driver.stop(vm_id)                   idempotent; removes EVERYTHING the VM created

Everything one VM owns lives in one work directory, named after its id:
    <workdir>/<id>.sock   the API socket      <workdir>/<id>.ext4   its private copy of the disk
    <workdir>/<id>.pid    the process id      <workdir>/<id>.log    the serial console (kept for debugging
                                                                    only if KEEP_LOGS is set)
    <workdir>/<id>.vsock  host side of the vsock device, only when vsock is on (used by exec)
"""
import asyncio
import json
import os
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

READY_MARKER = "login:"
AGENT_PORT = 5000                                      # the guest agent listens here (guest/agent.c)
GUEST_CID = 3
EXEC_REPLY_LIMIT = 16 << 20                            # one JSON line: two 1 MiB streams, up to 6x bigger once escaped                                          # any value above 2 will do: one VM per socket
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")     # a vm id becomes part of a file name: keep it boring


class DriverError(RuntimeError):
    pass


@dataclass
class Handle:
    proc: asyncio.subprocess.Process
    buffer: str = ""                                        # the last few KB the guest printed
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    reader: asyncio.Task | None = None


class FirecrackerDriver:
    def __init__(self, *, binary: str, kernel: str, rootfs: str, workdir: str,
                 boot_args: str = "keep_bootcon console=ttyS0 reboot=k panic=1",
                 socket_wait: float = 2.0, ready_timeout: float = 10.0, term_grace: float = 1.0,
                 wait_for: str = "console", disk_strategy: str = "copy", keep_logs: bool = False,
                 ready_marker: str = READY_MARKER, vsock: bool = False) -> None:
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
        self._handles: dict[str, Handle] = {}
        self._work.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "FirecrackerDriver":
        env = os.environ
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
            ready_marker=env.get("MICROVM_READY_MARKER", READY_MARKER),
            vsock=env.get("MICROVM_VSOCK") == "1",
        )

    # ---- paths ---------------------------------------------------------------------------

    def _check(self, vm_id: str) -> None:
        if not ID_PATTERN.match(vm_id):
            raise DriverError(f"invalid vm id {vm_id!r}")

    def _path(self, vm_id: str, ext: str) -> Path:
        return self._work / f"{vm_id}.{ext}"

    def _pidfile(self, vm_id: str) -> Path:
        return self._path(vm_id, "pid")

    # ---- boot ----------------------------------------------------------------------------

    async def boot(self, vm_id: str, vcpus: int = 1, mem_mib: int = 128) -> dict[str, float]:
        """Returns how long each phase took, in milliseconds. Raises DriverError on any failure.
        On failure it does NOT clean up: the service always calls stop() after a failed boot."""
        self._check(vm_id)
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

        try:
            proc = await asyncio.create_subprocess_exec(
                self._binary, "--api-sock", str(sock),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True)                 # own session: our Ctrl-C does not reach it
        except OSError as exc:
            raise DriverError(f"cannot start {self._binary}: {exc}") from exc
        handle = Handle(proc)
        self._handles[vm_id] = handle
        self._pidfile(vm_id).write_text(str(proc.pid))
        handle.reader = asyncio.create_task(self._read_console(vm_id, handle))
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
        lap("configure")
        await self._put(sock, "/actions", {"action_type": "InstanceStart"}, handle)
        lap("instance_start")

        if self._wait_for == "console":
            await self._wait_for_ready(handle)
            lap("guest_ready")
        return phases

    async def _copy_disk(self, disk: Path) -> None:
        if self._disk_strategy == "cp":
            proc = await asyncio.create_subprocess_exec(
                "cp", "--sparse=always", self._rootfs, str(disk),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise DriverError(f"copying the disk failed: {err.decode(errors='replace').strip()}")
        else:
            try:
                await asyncio.to_thread(shutil.copyfile, self._rootfs, disk)   # off the event loop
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
        raw = json.dumps(body).encode()
        request = (f"PUT {path} HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n").encode() + raw
        deadline = time.monotonic() + self._socket_wait
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(str(sock))
                break
            except ConnectionRefusedError as exc:
                # The file exists after bind(). It accepts connections only after listen(). Wait for it.
                if time.monotonic() > deadline:
                    raise DriverError(f"cannot reach the API socket for PUT {path}: {exc}") from exc
                await asyncio.sleep(0.005)
            except OSError as exc:
                raise DriverError(f"cannot reach the API socket for PUT {path}: {exc}") from exc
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
            raise DriverError(f"bad answer to PUT {path}: {exc!r}") from exc
        finally:
            writer.close()
        if not 200 <= status < 300:
            try:
                message = json.loads(payload).get("fault_message", payload.decode())
            except ValueError:
                message = payload.decode(errors="replace")
            raise DriverError(f"PUT {path} returned {status}: {message}")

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
            raise DriverError(f"firecracker exited with code {handle.proc.returncode} during boot: {self._tail(handle)}")
        raise DriverError(f"guest never printed {self._ready_marker!r} within {self._ready_timeout}s: {self._tail(handle)}")

    # ---- stop ----------------------------------------------------------------------------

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
        for ext in ("sock", "ext4", "pid") + (() if self._keep_logs else ("log",)):
            self._path(vm_id, ext).unlink(missing_ok=True)
        for leftover in self._work.glob(f"{vm_id}.vsock*"):      # the device also makes <id>.vsock_<port> files
            leftover.unlink(missing_ok=True)

    # ---- inspection ----------------------------------------------------------------------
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
            if (ext in ("sock", "ext4", "pid") or ext.startswith("vsock")) and ID_PATTERN.match(stem):
                ids.add(stem)
        return ids

    # ---- exec ----------------------------------------------------------------------------

    async def exec(self, vm_id: str, cmd: str, timeout: float = 10.0) -> dict:
        """Run `sh -c cmd` inside the guest. Returns exit_code, stdout, stderr, timed_out, duration_ms.
        Firecracker shows the guest's vsock device as a unix socket on the host: connect to it, name the
        agent's port with `CONNECT <port>`, then send one JSON line and read one JSON line back."""
        self._check(vm_id)
        path = self._path(vm_id, "vsock")
        if not path.exists():
            raise DriverError("this VM has no vsock device (start the service with MICROVM_VSOCK=1)")
        started = time.perf_counter()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(path), limit=EXEC_REPLY_LIMIT), 5.0)
        except (OSError, asyncio.TimeoutError) as exc:
            raise DriverError(f"cannot reach the vsock socket: {exc!r}") from exc
        try:
            writer.write(f"CONNECT {AGENT_PORT}\n".encode())
            await writer.drain()
            answer = await asyncio.wait_for(reader.readline(), 5.0)
            if not answer.startswith(b"OK"):
                raise DriverError(f"the guest agent did not accept the connection: {answer!r}")
            writer.write(json.dumps({"cmd": cmd, "timeout": timeout}).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout + 5.0)
            if not line:
                raise DriverError("the guest agent closed the connection without answering")
            result = json.loads(line)
        except (asyncio.TimeoutError, ConnectionError, ValueError) as exc:     # ValueError covers bad JSON and an oversized line
            raise DriverError(f"exec failed: {exc!r}") from exc
        finally:
            writer.close()
        result["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return result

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