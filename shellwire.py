"""The host side of the shell protocol. The guest agent (guest/agent.py) has the other side.

A frame is one type byte, a 4-byte big-endian length and the payload. See the top of guest/agent.py.
"""
import asyncio
import struct

DATA, RESIZE, EXIT = 0, 1, 2
MAX_FRAME = 1 << 20


def pack(kind: int, payload: bytes = b"") -> bytes:
    return bytes([kind]) + len(payload).to_bytes(4, "big") + payload


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    """The next frame, or None when the other side has closed the connection."""
    try:
        head = await reader.readexactly(5)
        size = int.from_bytes(head[1:], "big")
        if size > MAX_FRAME:
            raise ValueError(f"frame of {size} bytes")
        return head[0], await reader.readexactly(size)
    except (asyncio.IncompleteReadError, ConnectionError):
        return None


class ShellSession:
    """One shell in one guest. `read()` gives what the shell prints. The other methods send to it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer

    async def read(self) -> tuple[int, bytes] | None:
        return await read_frame(self._reader)

    async def send_input(self, data: bytes) -> None:
        for start in range(0, len(data), MAX_FRAME):        # one frame never passes the limit
            self._writer.write(pack(DATA, data[start:start + MAX_FRAME]))
        await self._writer.drain()

    async def resize(self, cols: int, rows: int) -> None:
        self._writer.write(pack(RESIZE, struct.pack(">HH", cols, rows)))
        await self._writer.drain()

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except (ConnectionError, OSError):
            pass


def exit_code(payload: bytes) -> int:
    return struct.unpack(">i", payload)[0]