"""Tests for the shell of the guest agent.

They run the real agent code on the host, with a real pseudo-terminal and a real `sh`. Only the
connection differs: a socket pair stands in for vsock. No VM is needed.
"""
import importlib.util
import json
import os
import re
import socket
import struct
import threading
import time
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "guest" / "agent.py"
spec = importlib.util.spec_from_file_location("guest_agent", AGENT)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class Shell:
    """The host side of a shell session: it sends frames and collects what comes back."""

    def __init__(self, cols: int = 100, rows: int = 30) -> None:
        self.host, guest = socket.socketpair()
        self.thread = threading.Thread(
            target=agent.handle, args=(guest,), daemon=True)
        self.thread.start()
        self.host.sendall(
            (json.dumps({"shell": {"cols": cols, "rows": rows}}) + "\n").encode())
        self.text = b""
        self.exit_code = None
        self.buffer = bytearray()
        assert self.host.recv(64) == b'{"shell": "ok"}\n'

    def send(self, kind: int, payload: bytes = b"") -> None:
        self.host.sendall(agent.pack(kind, payload))

    def type(self, line: str) -> None:
        self.send(agent.DATA, line.encode())

    def pump(self, timeout: float) -> bool:
        """Read for up to `timeout` seconds. False when the guest closed the connection."""
        self.host.settimeout(timeout)
        try:
            chunk = self.host.recv(65536)
        except socket.timeout:
            return True
        if not chunk:
            return False
        self.buffer += chunk
        for kind, payload in agent.take_frames(self.buffer):
            if kind == agent.DATA:
                self.text += payload
            elif kind == agent.EXIT:
                self.exit_code = struct.unpack(">i", payload)[0]
        return True

    def wait_for(self, needle: str, seconds: float = 10.0) -> str:
        end = time.monotonic() + seconds
        while needle.encode() not in self.text:
            if time.monotonic() > end or not self.pump(0.2):
                raise AssertionError(
                    f"{needle!r} did not appear. Output so far: {self.text[-300:]!r}")
        return self.text.decode(errors="replace")

    def wait_for_number(self, name: str, seconds: float = 10.0) -> int:
        """Wait until the shell printed `name=<digits>`. The typed command shows `name=$$`, so digits prove the output."""
        end = time.monotonic() + seconds
        while not (found := re.search(name.encode() + rb"=(\d+)", self.text)):
            if time.monotonic() > end or not self.pump(0.2):
                raise AssertionError(
                    f"{name}= did not appear. Output so far: {self.text[-300:]!r}")
        return int(found.group(1))

    def wait_for_exit(self, seconds: float = 10.0) -> int:
        end = time.monotonic() + seconds
        while self.exit_code is None:
            if time.monotonic() > end or not self.pump(0.2):
                break
        assert self.exit_code is not None, f"no exit frame. Output so far: {self.text[-300:]!r}"
        return self.exit_code

    def close(self) -> None:
        self.host.close()
        self.thread.join(10)


@pytest.fixture
def shell():
    session = Shell()
    yield session
    session.close()


def gone(pid: int, seconds: float = 8.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            # a child of this test is a zombie until reaped
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return True
        except ChildProcessError:
            pass
        time.sleep(0.05)
    return False


def test_frames_are_taken_in_order_and_partial_frames_wait():
    buffer = bytearray(agent.pack(agent.DATA, b"ab") +
                       agent.pack(agent.RESIZE, b"1234") + agent.pack(agent.DATA, b"xyz")[:4])
    assert list(agent.take_frames(buffer)) == [
        (agent.DATA, b"ab"), (agent.RESIZE, b"1234")]
    buffer += agent.pack(agent.DATA, b"xyz")[4:]
    assert list(agent.take_frames(buffer)) == [
        (agent.DATA, b"xyz")] and not buffer


def test_a_frame_that_is_too_big_is_refused():
    with pytest.raises(ValueError):
        list(agent.take_frames(
            bytearray(bytes([0]) + (agent.MAX_FRAME + 1).to_bytes(4, "big"))))


def test_the_shell_runs_a_command(shell):
    shell.type("echo $((6*7))\n")
    shell.wait_for("42")


def test_the_shell_has_a_terminal(shell):
    shell.type("tty\n")
    assert "/dev/pts/" in shell.wait_for("/dev/pts/")


def test_the_exit_code_comes_back(shell):
    shell.type("exit 3\n")
    assert shell.wait_for_exit() == 3


def test_the_first_size_is_used(shell):
    shell.type("stty size\n")
    shell.wait_for("30 100")


def test_resize_changes_the_size(shell):
    shell.send(agent.RESIZE, struct.pack(">HH", 120, 40))
    shell.type("stty size\n")
    shell.wait_for("40 120")


def test_ctrl_c_stops_the_job_and_not_the_shell(shell):
    shell.type("sleep 60\n")
    time.sleep(0.5)
    shell.send(agent.DATA, b"\x03")
    shell.type("echo $((20+1))\n")
    shell.wait_for("21", 5)
    assert shell.exit_code is None


def test_input_in_small_pieces_works(shell):
    wire = agent.pack(agent.DATA, b"echo $((9*9))\n")
    # one byte per send: frames cross every boundary
    for i in range(len(wire)):
        shell.host.sendall(wire[i:i + 1])
        time.sleep(0.002)
    shell.wait_for("81")


def test_a_lot_of_output_arrives_whole(shell):
    shell.type("head -c 3000000 /dev/zero | tr '\\000' x; echo $((1000+1))\n")
    shell.wait_for("1001", 30)
    assert shell.text.count(b"x") >= 3_000_000


def test_when_the_host_leaves_the_shell_and_its_jobs_end(shell):
    shell.type("echo pid=$$; sleep 300 & echo job=$!\n")
    shell_pid, job_pid = shell.wait_for_number(
        "pid"), shell.wait_for_number("job")
    shell.host.close()
    shell.thread.join(10)
    assert not shell.thread.is_alive()
    assert gone(shell_pid) and gone(job_pid)


def test_a_bad_frame_ends_the_session_and_the_shell(shell):
    shell.type("echo pid=$$\n")
    pid = shell.wait_for_number("pid")
    shell.host.sendall(bytes([0]) + (agent.MAX_FRAME + 1).to_bytes(4, "big"))
    shell.thread.join(10)
    assert not shell.thread.is_alive()
    assert gone(pid)


def test_a_silly_size_is_made_sensible():
    session = Shell(cols=0, rows=-5)
    try:
        session.type("stty size\n")
        session.wait_for("1 1")
    finally:
        session.close()


def test_an_ordinary_command_still_works_on_the_same_agent():
    host, guest = socket.socketpair()
    thread = threading.Thread(target=agent.handle, args=(guest,), daemon=True)
    thread.start()
    host.sendall(b'{"cmd": "echo hi", "timeout": 5}\n')
    reply = json.loads(host.makefile().readline())
    assert reply["stdout"] == "hi\n" and reply["exit_code"] == 0
    host.close()
    thread.join(5)


def test_a_shell_that_cannot_start_says_why(monkeypatch):
    def no_terminal(cols, rows):
        raise OSError("no /dev/pts")
    monkeypatch.setattr(agent, "open_terminal", no_terminal)
    host, guest = socket.socketpair()
    thread = threading.Thread(target=agent.handle, args=(guest,), daemon=True)
    thread.start()
    host.sendall(b'{"shell": {"cols": 80, "rows": 24}}\n')
    reply = json.loads(host.makefile().readline())
    assert "cannot start a shell" in reply["error"] and "no /dev/pts" in reply["error"]
    thread.join(5)
    assert not thread.is_alive()
    host.close()


def test_the_guest_mounts_devpts_before_the_agent_starts():
    # Without /dev/pts the guest cannot give out terminals. A host with /dev/pts hides this, so check the file.
    init = (AGENT.parent / "init.sh").read_text()
    assert "devpts" in init and init.index(
        "devpts") < init.index("python3 /agent.py")


def test_a_home_folder_we_cannot_enter_is_not_used(monkeypatch):
    # The guest agent runs as root, but this test runs as you. Your host has /root and you cannot enter it.
    monkeypatch.setattr(agent.os, "access", lambda *_a, **_k: False)
    session = Shell()
    try:
        session.type("echo here=$(pwd)x\n")
        session.wait_for("here=/x")
    finally:
        session.close()
