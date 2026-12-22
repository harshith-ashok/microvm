"""Limit how many commands run at the same time.

Many commands at once make every command slow, because the VMs share the host CPUs.
The gate lets `limit` commands run. The others wait in line.
When the line is full, the gate refuses the request at once.
"""
import asyncio


class Busy(Exception):
    """The line is full. The caller should retry later."""


class ExecGate:
    def __init__(self, limit: int, max_waiting: int) -> None:
        if limit < 1 or max_waiting < 0:
            raise ValueError(
                "limit must be 1 or more and max_waiting must be 0 or more")
        self.limit = limit
        self.max_waiting = max_waiting
        self.running = 0
        self.waiting = 0
        self._slots: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        # A semaphore belongs to one event loop. Tests use one loop per test, so make it when the loop changes.
        loop = asyncio.get_running_loop()
        if self._slots is None or self._loop is not loop:
            self._slots, self._loop = asyncio.Semaphore(self.limit), loop
            self.running = self.waiting = 0
        return self._slots

    async def __aenter__(self) -> "ExecGate":
        slots = self._semaphore()
        if self.running >= self.limit and self.waiting >= self.max_waiting:
            raise Busy(
                f"{self.running} commands are running and {self.waiting} are waiting")
        self.waiting += 1
        try:
            # a cancel here (client left) gives back nothing: we hold no slot yet
            await slots.acquire()
        finally:
            self.waiting -= 1
        self.running += 1
        return self

    async def __aexit__(self, *_exc) -> None:
        self.running -= 1
        self._slots.release()
