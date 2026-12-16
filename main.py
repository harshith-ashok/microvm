import asyncio
import os
import random
import time
import uuid
from contextlib import asynccontextmanager
from enum import Enum

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from store import InsertResult, Store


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

    async def boot(self, vm_id: str, vcpus: int = 1, mem_mib: int = 128) -> dict | None:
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


LIVE = {State.PENDING, State.STARTING, State.RUNNING}
# states that still hold something on the host
ACTIVE = LIVE | {State.STOPPING}

store = Store(os.environ.get("MICROVM_DB", "microvm.db"))
if os.environ.get("MICROVM_DRIVER") == "firecracker":
    from firecracker_driver import FirecrackerDriver
    driver = FirecrackerDriver.from_env()
else:
    driver = FakeDriver()
BOOT_TIMEOUT = float(os.environ.get("BOOT_TIMEOUT", "5"))   # seconds
# VMs allowed to exist at once
MAX_LIVE = int(os.environ.get("MAX_LIVE", "100"))
BOOTS: dict[str, asyncio.Task] = {}       # VMs booting right now
STOPS: dict[str, asyncio.Task] = {}       # VMs being stopped right now


def spawn(registry: dict, vm_id: str, coro) -> asyncio.Task:
    """Run `coro` as a task that others can find (and wait for) in `registry` until it ends."""
    task = asyncio.create_task(coro)
    registry[vm_id] = task
    task.add_done_callback(lambda _t: registry.pop(vm_id, None))
    return task


async def wait_for_boot(vm_id: str) -> None:
    """Wait until the VM has stopped changing: its boot is over and any stop has finished."""
    boot = BOOTS.get(vm_id)
    if boot is not None:
        try:
            # shield: a dropped client must not abort the boot
            await asyncio.shield(boot)
        except asyncio.CancelledError:
            if not boot.cancelled():         # we were cancelled, so propagate
                raise
            # else: a delete cancelled the boot. Fall through and wait for that delete to finish.
    stop = STOPS.get(vm_id)
    if stop is not None:
        await asyncio.shield(stop)


async def cleanup(vm_id: str) -> str | None:
    """Best-effort removal of everything a VM created. Returns an error text, or None if clean."""
    try:
        await driver.stop(vm_id)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


async def boot_vm(vm_id: str) -> None:
    """Never raises (except when cancelled). Every state change is a compare-and-set, so a
    delete that gets there first always wins and a late boot can never overwrite it."""
    if not store.transition(vm_id, {State.PENDING}, State.STARTING):
        return                                           # deleted before it began
    started = time.perf_counter()
    try:
        spec = store.get(vm_id)
        phases = await asyncio.wait_for(driver.boot(vm_id, spec["vcpus"], spec["mem_mib"]), BOOT_TIMEOUT)
    except Exception as exc:
        if isinstance(exc, asyncio.TimeoutError):
            reason = f"boot timed out after {BOOT_TIMEOUT}s"
        else:
            reason = f"{type(exc).__name__}: {exc}"
        # remove the half-built VM
        cleanup_error = await cleanup(vm_id)
        if cleanup_error:
            reason += f" (cleanup also failed: {cleanup_error})"
        store.transition(vm_id, {State.STARTING},
                         State.FAILED, error=reason, note=reason)
        return
    boot_ms = round((time.perf_counter() - started) * 1000, 1)
    # False here means a delete got in first. stop_vm owns the cleanup in that case.
    # the real driver reports where the time went
    note = f"boot phases (ms): {phases}" if phases else None
    store.transition(vm_id, {State.STARTING},
                     State.RUNNING, boot_ms=boot_ms, note=note)


async def stop_vm(vm_id: str) -> None:
    """Runs once per VM (registered in STOPS). Never raises."""
    boot = BOOTS.get(vm_id)
    if boot is not None:                                 # stopped mid-boot: cancel it first
        boot.cancel()
        await asyncio.gather(boot, return_exceptions=True)
    error = await cleanup(vm_id)
    if error:
        reason = f"stop failed: {error}"
        store.transition(vm_id, {State.STOPPING},
                         State.FAILED, error=reason, note=reason)
    else:
        store.transition(vm_id, {State.STOPPING}, State.STOPPED)


async def delete_by_id(vm_id: str) -> dict | None:
    """Idempotent. Everyone who asks while a stop is under way waits for that same stop."""
    vm = store.get(vm_id)
    if vm is None:
        return None
    if vm["state"] in (State.STOPPED.value, State.FAILED.value):
        return vm
    task = STOPS.get(vm_id)
    if task is None:
        # exactly one caller wins this
        if store.transition(vm_id, LIVE, State.STOPPING):
            task = spawn(STOPS, vm_id, stop_vm(vm_id))
        else:
            task = STOPS.get(vm_id)
    if task is not None:
        await asyncio.shield(task)
    return store.get(vm_id)


async def shutdown_all() -> None:
    """Graceful shutdown: stop every VM that still holds something on the host."""
    ids = [v["id"] for v in store.list_by_states(ACTIVE)]
    await asyncio.gather(*(delete_by_id(i) for i in ids))


async def recover() -> int:
    """Run at startup. A VM that is not finished belongs to a process that died."""
    settled = 0
    for vm in store.list_by_states(ACTIVE):
        before = State(vm["state"])
        # kill whatever the dead process left
        error = await cleanup(vm["id"])
        if before is State.STOPPING and error is None:
            store.transition(
                vm["id"], {before}, State.STOPPED, note="finished stopping after restart")
        else:
            reason = "orphaned by service restart"
            if error:
                reason += f" (cleanup also failed: {error})"
            store.transition(vm["id"], {before},
                             State.FAILED, error=reason, note=reason)
        settled += 1
    return settled


@asynccontextmanager
async def lifespan(_app):
    await recover()
    try:
        yield
    finally:
        await shutdown_all()


app = FastAPI(lifespan=lifespan)


@app.post("/vms")
async def create_vm(body: CreateVM, idempotency_key: str | None = Header(default=None)):
    vm = {
        "id": uuid.uuid4().hex[:12],
        "vcpus": body.vcpus,
        "mem_mib": body.mem_mib,
        "idempotency_key": idempotency_key,
        "state": State.PENDING.value,
        "boot_ms": None,
        "error": None,
        "history": [{"state": State.PENDING.value, "at": time.time(), "note": None}],
    }
    result = store.insert(vm, MAX_LIVE)

    if result is InsertResult.FULL:
        return JSONResponse({"detail": f"at capacity ({MAX_LIVE} VMs)"}, status_code=503,
                            headers={"Retry-After": "1"})

    if result is InsertResult.DUPLICATE_KEY:
        # Someone already used this key. Return THEIR vm; never boot a second one.
        existing = store.get_by_key(idempotency_key)
        if (existing["vcpus"], existing["mem_mib"]) != (body.vcpus, body.mem_mib):
            raise HTTPException(
                status_code=409, detail="Idempotency-Key reused with a different request")
        # first request still booting: wait for it
        await wait_for_boot(existing["id"])
        current = store.get(existing["id"])
        return JSONResponse(current, status_code=502 if current["state"] == "failed" else 200)

    spawn(BOOTS, vm["id"], boot_vm(vm["id"]))
    await wait_for_boot(vm["id"])
    # the database is the truth, not our copy
    current = store.get(vm["id"])
    return JSONResponse(current, status_code=502 if current["state"] == "failed" else 201)


@app.delete("/vms/{vm_id}")
async def delete_vm(vm_id: str):
    vm = await delete_by_id(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    return vm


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
