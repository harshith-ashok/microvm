#!/usr/bin/env python3
"""A stand-in for the `firecracker` binary, so the driver can be tested without KVM.

It behaves like the real thing where it matters: it creates the API socket named by
--api-sock, accepts the same PUT requests, rejects what the real one rejects (missing kernel,
missing disk, starting without a kernel), and after InstanceStart prints a boot log ending in
a login prompt on stdout (the serial console).

Behaviour is chosen with environment variables:
    FAKE_FC_MODE      ok (default) | fail:/some/path | exit_early | no_socket | no_ready | slow_chars | slow_api:<ms>
    FAKE_FC_BOOT_MS   delay between InstanceStart and the login prompt (default 30)
    FAKE_FC_LOG       if set, every request received is appended there as one JSON line
"""
import asyncio
import json
import os
import sys

MODE = os.environ.get("FAKE_FC_MODE", "ok")
BOOT_MS = int(os.environ.get("FAKE_FC_BOOT_MS", "30"))
LOG = os.environ.get("FAKE_FC_LOG")


def say(text: str) -> None:
    print(text, flush=True)


def reply(status: int, reason: str, body: dict | None = None) -> bytes:
    raw = json.dumps(body).encode() if body is not None else b""
    head = f"HTTP/1.1 {status} {reason}\r\nServer: Fake Firecracker\r\nContent-Length: {len(raw)}\r\n"
    if raw:
        head += "Content-Type: application/json\r\n"
    return head.encode() + b"\r\n" + raw


async def main() -> None:
    args = sys.argv[1:]
    if "--api-sock" not in args:
        say("fake firecracker: --api-sock is required")
        sys.exit(2)
    sock = args[args.index("--api-sock") + 1]

    if MODE == "exit_early":
        say("fake firecracker: Failed to bind the API socket (simulated)")
        sys.exit(1)
    if MODE == "no_socket":
        await asyncio.sleep(3600)

    config: dict[str, dict] = {}
    started = asyncio.Event()

    async def boot_guest() -> None:

        say("[    0.000000] Booting Linux on physical CPU 0x0000000000")
        await asyncio.sleep(BOOT_MS / 1000)
        say("[    0.031000] Run /sbin/init as init process")
        if MODE == "slow_chars":                      # a real serial console can trickle out one byte at a time
            for ch in "\nUbuntu 24.04 LTS fake-vm ttyS0\n\nfake-vm login: ":
                sys.stdout.write(ch)
                sys.stdout.flush()
                await asyncio.sleep(0.005)
        elif MODE != "no_ready":
            say("\nUbuntu 24.04 LTS fake-vm ttyS0\n\nfake-vm login: ")

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            length = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            body = json.loads(await reader.readexactly(length)) if length else {}
            if LOG:
                with open(LOG, "a") as f:
                    f.write(json.dumps({"sock": sock, "method": method, "path": path, "body": body}) + "\n")
            if MODE.startswith("slow_api:"):
                await asyncio.sleep(int(MODE.split(":", 1)[1]) / 1000)

            def fault(message: str) -> bytes:
                return reply(400, "Bad Request", {"fault_message": message})

            if MODE == f"fail:{path}":
                out = fault(f"injected failure on {path}")
            elif method != "PUT":
                out = fault("only PUT is supported by the fake")
            elif path == "/boot-source":
                if not os.path.exists(body.get("kernel_image_path", "")):
                    out = fault("Boot source error: The kernel file cannot be opened: No such file or directory (os error 2)")
                else:
                    config["boot"] = body
                    out = reply(204, "No Content")
            elif path.startswith("/drives/"):
                if not os.path.exists(body.get("path_on_host", "")):
                    out = fault("Drive config error: Unable to create the virtio block device: No such file or directory (os error 2)")
                else:
                    config["drive"] = body
                    out = reply(204, "No Content")
            elif path == "/machine-config":
                config["machine"] = body
                out = reply(204, "No Content")
            elif path == "/actions" and body.get("action_type") == "InstanceStart":
                if "boot" not in config:
                    out = fault("Cannot start microvm without kernel configuration.")
                else:
                    out = reply(204, "No Content")
                    started.set()
            else:
                out = fault(f"unknown request {method} {path}")
            writer.write(out)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_unix_server(handle, path=sock)
    async with server:
        await started.wait()
        await boot_guest()
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass