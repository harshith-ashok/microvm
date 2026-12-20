"""Tests for the WebSocket side of the shell (shell.py).

The shell is real: the guest agent's code runs on the host with a real pseudo-terminal. A socket pair
replaces vsock. The browser is a small stand-in object with the methods of a Starlette WebSocket.
The whole path through a real VM and real uvicorn is in test_shell.py.
"""
import asyncio
import json
import re
import socket
import struct
import threading

import pytest

import shell
from shellwire import ShellSession
from test_shell_agent import agent

pytestmark = pytest.mark.anyio


class Browser:
    """What a Starlette WebSocket offers, as far as shell.py uses it."""

    def __init__(self, query: str = "", origin: str | None = None, host: str = "vm:8000") -> None:
        self.headers = {"host": host, **({"origin": origin} if origin else {})}
        self.query_params = dict(p.split("=") for p in query.split("&") if p)
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.output = b""
        self.texts: list[dict] = []
        self.accepted = False
        self.closed_with: int | None = None

    async def accept(self):
        self.accepted = True

    async def receive(self):
        return await self.incoming.get()

    async def send_bytes(self, data: bytes):
        self.output += data

    async def send_text(self, text: str):
        self.texts.append(json.loads(text))

    async def close(self, code: int = 1000):
        self.closed_with = code

    def type(self, text: str):
        self.incoming.put_nowait({"type": "websocket.receive", "bytes": text.encode()})

    def say(self, message: dict):
        self.incoming.put_nowait({"type": "websocket.receive", "text": json.dumps(message)})

    def leave(self):
        self.incoming.put_nowait({"type": "websocket.disconnect"})

    async def wait_for(self, pattern: str, seconds: float = 10.0) -> str:
        for _ in range(int(seconds / 0.05)):
            found = re.search(pattern.encode(), self.output)
            if found:
                return found.group(0).decode()
            await asyncio.sleep(0.05)
        raise AssertionError(f"{pattern!r} did not appear. Output so far: {self.output[-300:]!r}")


class Guest:
    """A driver whose shell is the real agent behind a socket pair."""

    def __init__(self, state: str = "running") -> None:
        self.state = state
        self.threads: list[threading.Thread] = []
        self.sizes: list[tuple[int, int]] = []
        self.guest_sockets: list[socket.socket] = []

    def vm(self, vm_id: str):
        return None if vm_id == "nope" else {"id": vm_id, "state": self.state}

    async def shell(self, vm_id: str, cols: int, rows: int) -> ShellSession:
        self.sizes.append((cols, rows))
        host, guest = socket.socketpair()
        self.guest_sockets.append(guest)
        thread = threading.Thread(target=agent.handle, args=(guest,), daemon=True)
        thread.start()
        self.threads.append(thread)
        host.sendall((json.dumps({"shell": {"cols": cols, "rows": rows}}) + "\n").encode())
        reader, writer = await asyncio.open_unix_connection(sock=host)
        assert (await reader.readline()) == b'{"shell": "ok"}\n'
        return ShellSession(reader, writer)

    async def ended(self, seconds: float = 10.0) -> bool:
        for _ in range(int(seconds / 0.05)):
            if all(not t.is_alive() for t in self.threads):
                return True
            await asyncio.sleep(0.05)
        return False


@pytest.fixture
def guest():
    return Guest()


def registry(**kw) -> shell.Registry:
    return shell.Registry(**kw)


async def run(browser: Browser, guest: Guest, reg: shell.Registry | None = None, vm_id: str = "vm1"):
    """Start serve() in the background. The caller drives the browser."""
    reg = reg or registry()
    task = asyncio.create_task(shell.serve(browser, vm_id, reg, guest.vm, guest))
    return task, reg


async def test_input_goes_to_the_shell_and_output_comes_back(guest):
    browser = Browser()
    task, _ = await run(browser, guest)
    browser.type("echo $((6*7))\n")
    await browser.wait_for(r"42\r\n")
    browser.leave()
    await asyncio.wait_for(task, 10)


async def test_the_size_in_the_address_is_used(guest):
    browser = Browser("cols=132&rows=43")
    task, _ = await run(browser, guest)
    browser.type("stty size\n")
    await browser.wait_for(r"43 132\r\n")
    browser.leave()
    await asyncio.wait_for(task, 10)
    assert guest.sizes == [(132, 43)]


async def test_a_silly_size_is_made_sensible(guest):
    browser = Browser("cols=999999&rows=abc")
    task, _ = await run(browser, guest)
    browser.leave()
    await asyncio.wait_for(task, 10)
    assert guest.sizes == [(shell.MAX_SIZE, 24)]


async def test_a_resize_message_changes_the_size(guest):
    browser = Browser()
    task, _ = await run(browser, guest)
    browser.say({"resize": [101, 31]})
    browser.type("stty size\n")
    await browser.wait_for(r"31 101\r\n")
    browser.leave()
    await asyncio.wait_for(task, 10)


@pytest.mark.parametrize("text", ["not json", "{}", '{"resize": [0, 5]}', '{"resize": [100000, 5]}', '{"resize": "big"}', "[]"])
async def test_a_bad_text_message_is_ignored(guest, text):
    browser = Browser()
    task, _ = await run(browser, guest)
    browser.incoming.put_nowait({"type": "websocket.receive", "text": text})
    browser.type("echo $((5+5))\n")
    await browser.wait_for(r"\b10\r\n")
    assert not task.done()
    browser.leave()
    await asyncio.wait_for(task, 10)


async def test_when_the_shell_exits_the_browser_gets_the_code_and_a_clean_close(guest):
    browser = Browser()
    task, reg = await run(browser, guest)
    browser.type("exit 3\n")
    await asyncio.wait_for(task, 10)
    assert {"exit": 3} in browser.texts and browser.closed_with == 1000
    assert reg.count() == 0


async def test_when_the_browser_leaves_the_shell_ends(guest):
    browser = Browser()
    task, reg = await run(browser, guest)
    browser.type("echo $((30+3))\n")
    await browser.wait_for(r"33\r\n")
    browser.leave()
    await asyncio.wait_for(task, 10)
    assert await guest.ended() and reg.count() == 0


async def test_when_the_vm_ends_the_connection_the_browser_is_told(guest):
    browser = Browser()
    task, _ = await run(browser, guest)
    browser.type("echo $((30+3))\n")
    await browser.wait_for(r"33\r\n")
    guest.guest_sockets[0].shutdown(socket.SHUT_RDWR)          # the agent's side goes away, as when the VM dies
    await asyncio.wait_for(task, 10)
    assert any("closed" in t for t in browser.texts) and browser.closed_with == 1000


async def test_a_shell_with_no_traffic_is_closed(guest):
    browser = Browser()
    task, reg = await run(browser, guest, registry(idle_seconds=0.5))
    await asyncio.wait_for(task, 10)
    assert any("no input or output" in t.get("closed", "") for t in browser.texts)
    assert await guest.ended() and reg.count() == 0


async def test_traffic_keeps_a_shell_alive(guest):
    browser = Browser()
    task, _ = await run(browser, guest, registry(idle_seconds=1.0))
    for _ in range(6):                                           # 3 seconds of typing, longer than the idle limit
        browser.type(" ")
        await asyncio.sleep(0.5)
    assert not task.done()
    browser.leave()
    await asyncio.wait_for(task, 10)


async def test_a_page_from_another_site_is_refused_before_accept(guest):
    browser = Browser(origin="http://evil.example", host="vm:8000")
    await asyncio.wait_for(shell.serve(browser, "vm1", registry(), guest.vm, guest), 5)
    assert not browser.accepted and browser.closed_with == 1008 and guest.sizes == []


async def test_a_page_from_the_same_site_is_accepted(guest):
    browser = Browser(origin="http://vm:8000", host="vm:8000")
    task, _ = await run(browser, guest)
    browser.type("echo $((40+4))\n")
    await browser.wait_for(r"44\r\n")
    browser.leave()
    await asyncio.wait_for(task, 10)


async def test_a_client_without_origin_is_accepted(guest):
    assert shell.same_origin(Browser())


async def test_an_unknown_vm_is_refused_with_a_reason(guest):
    browser = Browser()
    await asyncio.wait_for(shell.serve(browser, "nope", registry(), guest.vm, guest), 5)
    assert browser.accepted and browser.texts == [{"error": "vm not found"}] and guest.sizes == []


async def test_a_vm_that_is_not_running_is_refused_with_a_reason():
    browser, guest = Browser(), Guest(state="stopped")
    await asyncio.wait_for(shell.serve(browser, "vm1", registry(), guest.vm, guest), 5)
    assert "stopped" in browser.texts[0]["error"] and guest.sizes == []


async def test_a_driver_without_a_shell_is_refused_with_a_reason():
    browser = Browser()
    await asyncio.wait_for(shell.serve(browser, "vm1", registry(), Guest().vm, object()), 5)
    assert "no shell" in browser.texts[0]["error"]


async def test_a_driver_that_cannot_start_a_shell_gives_the_reason(guest):
    async def broken(*a):
        raise RuntimeError("the guest did not accept the connection within 5s")
    guest.shell = broken
    browser = Browser()
    await asyncio.wait_for(shell.serve(browser, "vm1", registry(), guest.vm, guest), 5)
    assert "did not accept" in browser.texts[0]["error"] and browser.closed_with == 1008


async def test_the_limit_per_vm_holds_and_frees_when_a_shell_ends(guest):
    reg = registry(per_vm=2)
    first, second, third = Browser(), Browser(), Browser()
    t1, _ = await run(first, guest, reg)
    t2, _ = await run(second, guest, reg)
    await asyncio.sleep(0.3)
    await asyncio.wait_for(shell.serve(third, "vm1", reg, guest.vm, guest), 5)
    assert "2 shells are open" in third.texts[0]["error"] and len(guest.sizes) == 2
    first.leave()
    await asyncio.wait_for(t1, 10)
    fourth = Browser()
    t4, _ = await run(fourth, guest, reg)
    fourth.type("echo $((50+5))\n")
    await fourth.wait_for(r"55\r\n")
    for b, t in ((second, t2), (fourth, t4)):
        b.leave()
        await asyncio.wait_for(t, 10)


async def test_the_limit_is_per_vm(guest):
    reg = registry(per_vm=1)
    a, b = Browser(), Browser()
    ta, _ = await run(a, guest, reg, "vmA")
    tb, _ = await run(b, guest, reg, "vmB")
    await asyncio.sleep(0.3)
    assert len(guest.sizes) == 2
    for browser, task in ((a, ta), (b, tb)):
        browser.leave()
        await asyncio.wait_for(task, 10)


async def test_close_all_ends_every_shell(guest):
    reg = registry()
    browsers = [Browser(), Browser()]
    tasks = [(await run(b, guest, reg, f"vm{i}"))[0] for i, b in enumerate(browsers)]
    await asyncio.sleep(0.3)
    assert reg.count() == 2
    await reg.close_all()
    assert [b.closed_with for b in browsers] == [1001, 1001]
    for b in browsers:
        b.leave()
    for t in tasks:
        await asyncio.wait_for(t, 10)
    assert await guest.ended() and reg.count() == 0