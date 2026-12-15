import asyncio
import os
import random
import time
import uuid
from enum import Enum

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from store import Store


class State(str, Enum):
    PENDING = "pending"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class CreateVM(BaseModel):
    vcpus: int = Field(1, ge=1, le=8)
    mem_mib: int = Field(128, ge=64, le=4096)


class FakeDriver:
    def __init__(self) -> None:
        self.fail_next = False
        self.hang_boots = False       # boots never finish (to test timeouts)
        self.fail_stops = False       # stop() raises (to test failed cleanup)
        self.boot_calls = 0
        self.stop_calls = 0
        self.fail_rate = float(os.environ.get("FAKE_FAIL_RATE", "0"))
        self.latency = float(os.environ.get("FAKE_LATENCY", "0.05"))
        # What exists on the "host" (the process, the disk copy). In the real driver these
        # exist from the moment boot starts, so a failed boot must remove them.
        self.resources: set[str] = set()

    async def boot(self, vm_id: str) -> None:
        self.boot_calls += 1
        self.resources.add(vm_id)
        if self.hang_boots:
            await asyncio.sleep(3600)
        await asyncio.sleep(self.latency)
        if self.fail_next or random.random() < self.fail_rate:
            self.fail_next = False
            raise RuntimeError("simulated boot failure")

    async def stop(self, vm_id: str) -> None:
        """Must be idempotent: stopping something that is already gone is not an error."""
        self.stop_calls += 1
        if self.fail_stops:
            raise RuntimeError("simulated stop failure")
        self.resources.discard(vm_id)


store = Store(os.environ.get("MICROVM_DB", "microvm.db"))
driver = FakeDriver()
BOOT_TIMEOUT = float(os.environ.get("BOOT_TIMEOUT", "5"))   # seconds
BOOTS: dict[str, asyncio.Task] = {}   # VMs that are booting right now
app = FastAPI()


def record(vm: dict, state: State, note: str | None = None) -> None:
    """Update state + history in memory. The only place state changes."""
    vm["state"] = state.value
    vm["history"].append(
        {"state": state.value, "at": time.time(), "note": note})


def set_state(vm: dict, state: State, note: str | None = None) -> None:
    record(vm, state, note)
    store.save(vm)


async def cleanup(vm_id: str) -> str | None:
    """Best-effort removal of everything a VM created. Returns an error text, or None if clean."""
    try:
        await driver.stop(vm_id)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


async def boot_vm(vm: dict) -> None:
    """Never raises: every failure ends as state 'failed', after cleanup."""
    set_state(vm, State.STARTING)
    started = time.perf_counter()
    try:
        await asyncio.wait_for(driver.boot(vm["id"]), BOOT_TIMEOUT)
    except Exception as exc:
        if isinstance(exc, asyncio.TimeoutError):
            reason = f"boot timed out after {BOOT_TIMEOUT}s"
        else:
            reason = f"{type(exc).__name__}: {exc}"
        # remove the half-built VM
        cleanup_error = await cleanup(vm["id"])
        if cleanup_error:
            reason += f" (cleanup also failed: {cleanup_error})"
        vm["error"] = reason
        set_state(vm, State.FAILED, reason)
        return
    vm["boot_ms"] = round((time.perf_counter() - started) * 1000, 1)
    set_state(vm, State.RUNNING)


@app.post("/vms")
async def create_vm(body: CreateVM, idempotency_key: str | None = Header(default=None)):
    vm = {
        "id": uuid.uuid4().hex[:12],
        "vcpus": body.vcpus,
        "mem_mib": body.mem_mib,
        "idempotency_key": idempotency_key,
        "state": None,
        "boot_ms": None,
        "error": None,
        "history": [],
    }
    record(vm, State.PENDING)

    if not store.insert(vm):
        # Someone already used this key. Return THEIR vm; never boot a second one.
        existing = store.get_by_key(idempotency_key)
        if (existing["vcpus"], existing["mem_mib"]) != (body.vcpus, body.mem_mib):
            raise HTTPException(
                status_code=409, detail="Idempotency-Key reused with a different request")
        task = BOOTS.get(existing["id"])
        if task is not None:                 # first request still booting: wait for it
            await asyncio.shield(task)
        current = store.get(existing["id"])
        return JSONResponse(current, status_code=502 if current["state"] == "failed" else 200)

    task = asyncio.create_task(boot_vm(vm))
    BOOTS[vm["id"]] = task
    task.add_done_callback(lambda _t: BOOTS.pop(vm["id"], None))
    await asyncio.shield(task)
    return JSONResponse(vm, status_code=502 if vm["state"] == "failed" else 201)


@app.get("/vms")
async def list_vms(limit: int = 100, after: int = 0):
    vms, next_after = store.list(
        limit=max(1, min(limit, 1000)), after=max(0, after))
    return {"vms": vms, "next": next_after}


@app.get("/stats")
async def stats():
    counts = store.counts()
    return {**{s.value: counts.get(s.value, 0) for s in State}, "total": sum(counts.values())}


@app.get("/vms/{vm_id}")
async def get_vm(vm_id: str):
    vm = store.get(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    return vm
