"""The shell through everything: a browser stand-in, real uvicorn, a real VM, the real agent.

These tests need /dev/kvm, the agent image (with the shell, so rebuild it after you change guest/agent.py),
and the `websockets` package. They start the service as its own process.

    source env.sh
    MICROVM_ROOTFS=~/agent.ext4 uv run pytest tests/test_shell.py -v
"""
import json
import os
import time

import pytest

from test_chaos import Service

websockets = pytest.importorskip("websockets", reason="the websockets package is not installed")
from websockets.sync.client import connect  # noqa: E402


def _possible() -> bool:
    needed = ("FIRECRACKER_BIN", "MICROVM_KERNEL", "MICROVM_ROOTFS")
    return os.access("/dev/kvm", os.R_OK | os.W_OK) and all(os.environ.get(k) for k in needed)


pytestmark = pytest.mark.skipif(not _possible(), reason="needs /dev/kvm and the agent image settings")


class Terminal:
    """A browser's side of a shell: send input, read until a text appears."""

    def __init__(self, service: Service, vm_id: str, query: str = "cols=100&rows=30", **kw) -> None:
        self.ws = connect(f"ws://127.0.0.1:{service.port}/vms/{vm_id}/shell?{query}", open_timeout=20, **kw)
        self.output = b""
        self.messages: list[dict] = []

    def type(self, text: str) -> None:
        self.ws.send(text.encode())

    def read_until(self, needle: str, seconds: float = 15.0) -> str:
        end = time.monotonic() + seconds
        while needle.encode() not in self.output:
            left = end - time.monotonic()
            assert left > 0, f"{needle!r} did not appear. Output so far: {self.output[-300:]!r}"
            try:
                message = self.ws.recv(timeout=left)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                self.output += message
            else:
                self.messages.append(json.loads(message))
        return self.output.decode(errors="replace")

    def read_until_closed(self, seconds: float = 15.0) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                message = self.ws.recv(timeout=end - time.monotonic())
            except websockets.exceptions.ConnectionClosed:
                return
            except TimeoutError:
                break
            if isinstance(message, str):
                self.messages.append(json.loads(message))
        pytest.fail(f"the connection stayed open. Messages: {self.messages}")


@pytest.fixture
def service(tmp_path):
    svc = Service(tmp_path, max_live=10)
    svc.start()
    yield svc
    svc.stop()


@pytest.fixture
def vm_id(service):
    return service.create_running_vm()["id"]


def test_a_shell_in_the_guest(service, vm_id):
    term = Terminal(service, vm_id)
    term.type("echo $((6*7)); uname -s; stty size\n")
    text = term.read_until("30 100")
    assert "42" in text and "Linux" in text
    term.type("exit 5\n")
    term.read_until_closed()
    assert {"exit": 5} in term.messages


def test_resize_reaches_the_guest(service, vm_id):
    term = Terminal(service, vm_id)
    term.ws.send(json.dumps({"resize": [120, 40]}))
    term.type("stty size\n")
    term.read_until("40 120")
    term.ws.close()


def test_ctrl_c_stops_the_job_and_not_the_shell(service, vm_id):
    term = Terminal(service, vm_id)
    term.type("sleep 100\n")
    time.sleep(0.5)
    term.ws.send(b"\x03")
    term.type("echo $((20+1))\n")
    term.read_until("21")
    term.ws.close()


def test_closing_the_browser_ends_the_shell_in_the_guest(service, vm_id):
    term = Terminal(service, vm_id)
    term.type("echo up$((1+1))\n")
    term.read_until("up2")
    term.ws.close()
    for _ in range(50):                                      # the guest needs a moment to hang up the shell
        status, out = service.call("POST", f"/vms/{vm_id}/exec", {"cmd": "ps -o args | grep -c '[s]h -l'"})
        if status == 200 and out["stdout"].strip() == "0":
            return
        time.sleep(0.2)
    pytest.fail(f"a shell is left in the guest: {out}")


def test_deleting_the_vm_ends_the_shell(service, vm_id):
    term = Terminal(service, vm_id)
    term.type("echo up$((1+1))\n")
    term.read_until("up2")
    status, _ = service.call("DELETE", f"/vms/{vm_id}")
    assert status == 200
    term.read_until_closed()


def test_an_unknown_vm_says_why(service):
    term = Terminal(service, "nope")
    term.read_until_closed()
    assert {"error": "vm not found"} in term.messages


def test_a_page_from_another_site_is_refused(service, vm_id):
    with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
        Terminal(service, vm_id, additional_headers={"Origin": "http://evil.example"})
    assert refused.value.response.status_code == 403


def test_a_page_from_this_site_is_accepted(service, vm_id):
    term = Terminal(service, vm_id, additional_headers={"Origin": f"http://127.0.0.1:{service.port}"})
    term.type("echo up$((1+1))\n")
    term.read_until("up2")
    term.ws.close()