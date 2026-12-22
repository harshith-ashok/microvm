"""Guest agent: runs commands for the host over vsock.

Protocol, one request per connection, one JSON object per line:
    host  -> agent   {"cmd": "echo hi", "timeout": 5}
    agent -> host    {"exit_code": 0, "stdout": "hi\\n", "stderr": "", "timed_out": false}

A command runs as `sh -c <cmd>` in its own process group, so a timeout can kill everything it started.
Each output stream is cut at 1 MiB. The agent prints "microvm-ready" once it is listening, so the host's
ready marker means "can run commands".

A shell starts with a different first line:
    host  -> agent   {"shell": {"cols": 80, "rows": 24}}
    agent -> host    {"shell": "ok"}
If the shell cannot start, the agent answers {"error": "..."} and closes. Otherwise both sides send frames until the shell ends. A frame is one type byte, a 4-byte big-endian length
and the payload:
    host  -> agent   0 DATA    bytes for the shell's input
                     1 RESIZE  4 bytes: cols, rows (two 16-bit numbers)
    agent -> host    0 DATA    bytes the shell printed
                     2 EXIT    4 bytes: the exit code (a signed 32-bit number)
The shell runs on a pseudo-terminal, so Ctrl-C, colors, vim and top work. When the host closes the
connection, the agent hangs up the shell and kills what it started.
"""
import fcntl
import json
import os
import select
import signal
import socket
import struct
import subprocess
import termios
import threading

PORT = 5000
MAX_OUTPUT = 1 << 20
DATA, RESIZE, EXIT = 0, 1, 2
MAX_FRAME = 1 << 20
SHELL_ENV = {"TERM": "xterm-256color", "HOME": "/root", "LANG": "C.UTF-8",
             "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}


def run(cmd: str, timeout: float) -> dict:
    proc = subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, cwd="/")
    try:
        out, err = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        # the shell and everything it started
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        timed_out = True
    code = proc.returncode if proc.returncode >= 0 else 128 - \
        proc.returncode      # killed by signal n -> 128+n
    return {"exit_code": code, "timed_out": timed_out,
            "stdout": out[:MAX_OUTPUT].decode(errors="replace"),
            "stderr": err[:MAX_OUTPUT].decode(errors="replace")}


def pack(kind: int, payload: bytes = b"") -> bytes:
    return bytes([kind]) + len(payload).to_bytes(4, "big") + payload


def take_frames(buffer: bytearray):
    """Remove every complete frame from the front of the buffer and give it back as (type, payload)."""
    while len(buffer) >= 5:
        size = int.from_bytes(buffer[1:5], "big")
        if size > MAX_FRAME:
            raise ValueError(f"frame of {size} bytes")
        if len(buffer) < 5 + size:
            return
        kind, payload = buffer[0], bytes(buffer[5:5 + size])
        del buffer[:5 + size]
        yield kind, payload


def set_size(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def open_terminal(cols: int, rows: int):
    """Start `sh -l` on a new pseudo-terminal. It gets its own session and the terminal as its controlling
    terminal, so Ctrl-C reaches the foreground job and job control works."""
    master, slave = os.openpty()
    set_size(slave, cols, rows)
    # not isdir: a folder we may not enter fails the start
    home = SHELL_ENV["HOME"] if os.access(SHELL_ENV["HOME"], os.X_OK) else "/"
    proc = subprocess.Popen(["sh", "-l"], stdin=slave, stdout=slave, stderr=slave, env=SHELL_ENV, cwd=home,
                            start_new_session=True, close_fds=True,
                            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
    os.close(slave)
    os.set_blocking(master, False)
    return proc, master


def session_members(sid: int) -> list[int]:
    """Every process in the shell's session. A job that the shell started with & has its own process group,
    so a signal to the shell's group misses it. The session still holds it."""
    members = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                fields = open(
                    f"/proc/{name}/stat").read().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if int(fields[3]) == sid:                      # field 6 of stat: the session id
                members.append(int(name))
    return members


def hang_up(proc: subprocess.Popen) -> None:
    """End the shell and everything it started: hang up first, then kill what is left."""
    try:
        os.killpg(proc.pid, signal.SIGHUP)
    except ProcessLookupError:
        pass
    try:
        proc.wait(1.0)
    except subprocess.TimeoutExpired:
        pass
    for pid in session_members(proc.pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def read_all(master: int) -> bytes:
    """What the shell printed and we have not read yet."""
    chunks = []
    while True:
        try:
            data = os.read(master, 65536)
        except (BlockingIOError, OSError):
            break
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def shell_session(conn: socket.socket, cols: int, rows: int) -> None:
    try:
        proc, master = open_terminal(cols, rows)
    except Exception as exc:                          # tell the host why, instead of closing without a word
        conn.sendall(
            (json.dumps({"error": f"cannot start a shell: {exc!r}"}) + "\n").encode())
        return
    conn.sendall(b'{"shell": "ok"}\n')
    inbox, to_shell = bytearray(), bytearray()
    host_gone = False
    try:
        while not host_gone:
            readable, writable, _ = select.select(
                [conn, master], [master] if to_shell else [], [], 0.2)
            if master in readable:
                try:
                    data = os.read(master, 65536)
                except BlockingIOError:
                    data = None
                except OSError:                       # every holder of the terminal has gone away
                    data = b""
                if data == b"":
                    break
                if data:
                    conn.sendall(pack(DATA, data))
            if master in writable and to_shell:
                try:
                    del to_shell[:os.write(master, to_shell)]
                except BlockingIOError:
                    pass
                except OSError:
                    break
            if conn in readable:
                chunk = conn.recv(65536)
                if not chunk:
                    host_gone = True
                    break
                inbox += chunk
                for kind, payload in take_frames(inbox):
                    if kind == DATA:
                        to_shell += payload
                    elif kind == RESIZE and len(payload) == 4:
                        set_size(master, *struct.unpack(">HH", payload))
            if proc.poll() is not None:               # the shell is gone, although a child may hold the terminal
                break
        if not host_gone:
            try:
                # the shell may still be closing when the terminal ends
                proc.wait(1.0)
            except subprocess.TimeoutExpired:
                pass
            rest = read_all(master)
            if rest:
                conn.sendall(pack(DATA, rest))
    except (OSError, ValueError):
        # a broken connection or a bad frame ends the session
        host_gone = True
    finally:
        hang_up(proc)
        os.close(master)
    if not host_gone:
        code = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
        try:
            conn.sendall(pack(EXIT, struct.pack(">i", code)))
        except OSError:
            pass


def handle(conn: socket.socket) -> None:
    with conn:
        # a client that connects and says nothing must not hold a thread forever
        conn.settimeout(10)
        request = json.loads(conn.makefile().readline())
        conn.settimeout(None)
        if "shell" in request:
            size = request["shell"]
            shell_session(conn, max(1, min(int(size["cols"]), 1000)), max(
                1, min(int(size["rows"]), 1000)))
            return
        reply = run(str(request["cmd"]), float(request["timeout"]))
        conn.sendall((json.dumps(reply) + "\n").encode())


def serve(listener: socket.socket) -> None:
    while True:
        conn, _ = listener.accept()

        def guarded(c=conn):
            try:
                handle(c)
            except Exception:                         # a bad request must never take the agent down
                pass

        threading.Thread(target=guarded, daemon=True).start()


if __name__ == "__main__":
    listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    listener.bind((socket.VMADDR_CID_ANY, PORT))
    listener.listen()
    print("microvm-ready", flush=True)
    serve(listener)
