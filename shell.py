"""The WebSocket side of the shell: it copies bytes between a browser and a shell inside a VM.

Messages from the browser:  binary = input for the shell.   text = {"resize": [cols, rows]}.
Messages to the browser:    binary = what the shell printed.
                            text = {"exit": code} when the shell ends, {"closed": reason} when the connection ends
                            otherwise, {"error": reason} when no shell could start.
"""
import asyncio
import json
import logging
import time
from urllib.parse import urlsplit

from shellwire import DATA, EXIT, exit_code

log = logging.getLogger("microvm.shell")

MAX_SIZE = 500                                             # the most columns or rows a browser may ask for


class Registry:
    """The shells that are open now. It enforces the limit per VM and closes all of them at shutdown."""

    def __init__(self, per_vm: int = 4, idle_seconds: float = 900.0) -> None:
        self.per_vm, self.idle_seconds = per_vm, idle_seconds
        self._open: dict[str, list] = {}
        self.opened_total = 0

    def full(self, vm_id: str) -> bool:
        return len(self._open.get(vm_id, ())) >= self.per_vm

    def add(self, vm_id: str, ws) -> None:
        self._open.setdefault(vm_id, []).append(ws)
        self.opened_total += 1

    def remove(self, vm_id: str, ws) -> None:
        sockets = self._open.get(vm_id, [])
        if ws in sockets:
            sockets.remove(ws)
        if not sockets:
            self._open.pop(vm_id, None)

    def count(self) -> int:
        return sum(len(sockets) for sockets in self._open.values())

    async def close_all(self) -> None:
        for sockets in list(self._open.values()):
            for ws in list(sockets):
                try:
                    await ws.close(code=1001)              # going away
                except Exception:
                    pass


def same_origin(ws) -> bool:
    """A browser sends Origin on every WebSocket. A page from another site must not reach a shell here.
    A client without Origin (curl, a script) is not a browser page, so it passes."""
    origin = ws.headers.get("origin")
    return not origin or urlsplit(origin).netloc == ws.headers.get("host")


def size_from(query, name: str, default: int) -> int:
    try:
        return max(1, min(MAX_SIZE, int(query.get(name, default))))
    except (TypeError, ValueError):
        return default


async def refuse(ws, reason: str) -> None:
    try:
        await ws.send_text(json.dumps({"error": reason}))
        await ws.close(code=1008)
    except Exception:
        pass


async def serve(ws, vm_id: str, registry: Registry, get_vm, driver) -> None:
    if not same_origin(ws):
        await ws.close(code=1008)                          # before accept: the browser sees a refused connection
        return
    await ws.accept()
    vm = get_vm(vm_id)
    if vm is None:
        return await refuse(ws, "vm not found")
    if vm["state"] != "running":
        return await refuse(ws, f"vm is {vm['state']}, a shell needs a running vm")
    if not hasattr(driver, "shell"):
        return await refuse(ws, "this driver has no shell")
    if registry.full(vm_id):
        return await refuse(ws, f"{registry.per_vm} shells are open on this VM already")
    try:
        session = await driver.shell(vm_id, size_from(ws.query_params, "cols", 80), size_from(ws.query_params, "rows", 24))
    except Exception as exc:
        return await refuse(ws, f"cannot start a shell: {exc}")
    registry.add(vm_id, ws)
    log.info("shell opened vm=%s open=%d", vm_id, registry.count())
    try:
        reason = await bridge(ws, session, registry.idle_seconds)
    finally:
        registry.remove(vm_id, ws)
        await session.close()
    log.info("shell closed vm=%s reason=%s open=%d", vm_id, reason, registry.count())


async def bridge(ws, session, idle_seconds: float) -> str:
    """Copy both ways until one side ends. Returns why it ended."""
    last = time.monotonic()

    async def output() -> str:
        nonlocal last
        while True:
            frame = await session.read()
            if frame is None:
                await tell(ws, {"closed": "the VM ended the connection"})
                return "vm ended the connection"
            kind, payload = frame
            last = time.monotonic()
            if kind == DATA:
                await ws.send_bytes(payload)
            elif kind == EXIT:
                await tell(ws, {"exit": exit_code(payload)})
                return "shell exited"

    async def browser() -> str:
        nonlocal last
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return "browser left"
            last = time.monotonic()
            if message.get("bytes") is not None:
                await session.send_input(message["bytes"])
            elif message.get("text") is not None:
                await resize_from(session, message["text"])

    async def idle() -> str:
        while time.monotonic() - last < idle_seconds:
            await asyncio.sleep(min(1.0, max(0.05, idle_seconds / 4)))
        await tell(ws, {"closed": f"no input or output for {idle_seconds:g} s"})
        return "idle"

    tasks = [asyncio.create_task(c) for c in (output(), browser(), idle())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        first = next(iter(done))
        if first.exception():
            log.warning("shell bridge failed: %r", first.exception())
            reason = "error"
        else:
            reason = first.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    try:
        await ws.close(code=1000)
    except Exception:
        pass
    return reason


async def tell(ws, message: dict) -> None:
    try:
        await ws.send_text(json.dumps(message))
    except Exception:                                      # the browser is gone already
        pass


async def resize_from(session, text: str) -> None:
    try:
        cols, rows = json.loads(text)["resize"]
        cols, rows = int(cols), int(rows)
    except (ValueError, KeyError, TypeError):
        return                                             # not a resize: ignore it
    if 1 <= cols <= MAX_SIZE and 1 <= rows <= MAX_SIZE:
        await session.resize(cols, rows)