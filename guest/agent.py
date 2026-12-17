"""Guest agent: runs commands for the host over vsock.

Protocol, one request per connection, one JSON object per line:
    host  -> agent   {"cmd": "echo hi", "timeout": 5}
    agent -> host    {"exit_code": 0, "stdout": "hi\\n", "stderr": "", "timed_out": false}
"""
import json
import os
import signal
import socket
import subprocess
import threading

PORT = 5000
MAX_OUTPUT = 1 << 20


def run(cmd: str, timeout: float) -> dict:
    proc = subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, cwd="/")
    try:
        out, err = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        timed_out = True
    code = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
    return {"exit_code": code, "timed_out": timed_out,
            "stdout": out[:MAX_OUTPUT].decode(errors="replace"),
            "stderr": err[:MAX_OUTPUT].decode(errors="replace")}


def handle(conn: socket.socket) -> None:
    with conn:
        conn.settimeout(10) # timeout so that client is not held forever
        request = json.loads(conn.makefile().readline())
        conn.settimeout(None)
        reply = run(str(request["cmd"]), float(request["timeout"]))
        conn.sendall((json.dumps(reply) + "\n").encode())


def serve(listener: socket.socket) -> None:
    while True:
        conn, _ = listener.accept()

        def guarded(c=conn):
            try:
                handle(c)
            except Exception:
                pass

        threading.Thread(target=guarded, daemon=True).start()


if __name__ == "__main__":
    listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    listener.bind((socket.VMADDR_CID_ANY, PORT))
    listener.listen()
    print("microvm-ready", flush=True)
    serve(listener)