import asyncio
import collections
import logging
import os
import random
import time
import uuid
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

import metrics
import shell
from admission import Busy, ExecGate
from dashboard import PAGE
from ui import PAGE as UI_PAGE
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


class ExecRequest(BaseModel):
    cmd: str = Field(min_length=1, max_length=100_000)
    timeout: float = Field(10, gt=0, le=60)               # seconds the command may run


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

    async def exec(self, vm_id: str, cmd: str, timeout: float = 10.0) -> dict:
        raise RuntimeError("the fake driver has no guest to run commands in")

    async def alive_ids(self) -> set[str]:
        return set(self.resources)

    async def known_ids(self) -> set[str]:
        return set(self.resources)

    async def stop(self, vm_id: str) -> None:
        """Must be idempotent: stopping something that is already gone is not an error."""
        self.stop_calls += 1
        if self.fail_stops:
            raise RuntimeError("simulated stop failure")
        self.resources.discard(vm_id)


LIVE = {State.PENDING, State.STARTING, State.RUNNING}
ACTIVE = LIVE | {State.STOPPING}          # states that still hold something on the host

store = Store(os.environ.get("MICROVM_DB", "microvm.db"))
if os.environ.get("MICROVM_DRIVER") == "firecracker":
    from firecracker_driver import FirecrackerDriver
    driver = FirecrackerDriver.from_env()
else:
    driver = FakeDriver()
BOOT_TIMEOUT = float(os.environ.get("BOOT_TIMEOUT", "5"))   # seconds
MAX_LIVE = int(os.environ.get("MAX_LIVE", "100"))           # VMs allowed to exist at once
MAX_CONCURRENT_EXEC = int(os.environ.get("MAX_CONCURRENT_EXEC", "6"))   # commands that run at once. Set to the host CPU count.
MAX_EXEC_WAITING = int(os.environ.get("MAX_EXEC_WAITING", "256"))       # commands that may wait for a slot. More get 503.
RECONCILE_INTERVAL = float(os.environ.get("RECONCILE_INTERVAL", "5"))   # seconds between passes. 0 turns it off.
log = logging.getLogger("microvm")
COUNTERS: collections.Counter = collections.Counter()   # refused requests and reconciler repairs, since the start
EXEC_GATE = ExecGate(MAX_CONCURRENT_EXEC, MAX_EXEC_WAITING)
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
            await asyncio.shield(boot)       # shield: a dropped client must not abort the boot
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
            reason, kind = f"boot timed out after {BOOT_TIMEOUT}s", "boot_timeout"
        else:
            reason, kind = f"{type(exc).__name__}: {exc}", "boot_failed"
        cleanup_error = await cleanup(vm_id)             # remove the half-built VM
        if cleanup_error:
            reason += f" (cleanup also failed: {cleanup_error})"
        store.transition(vm_id, {State.STARTING}, State.FAILED, error=reason, note=reason, kind=kind)
        return
    boot_ms = round((time.perf_counter() - started) * 1000, 1)
    # False here means a delete got in first. stop_vm owns the cleanup in that case.
    note = f"boot phases (ms): {phases}" if phases else None   # the real driver reports where the time went
    store.transition(vm_id, {State.STARTING}, State.RUNNING, boot_ms=boot_ms, note=note, phases=phases)


async def stop_vm(vm_id: str) -> None:
    """Runs once per VM (registered in STOPS). Never raises."""
    boot = BOOTS.get(vm_id)
    if boot is not None:                                 # stopped mid-boot: cancel it first
        boot.cancel()
        await asyncio.gather(boot, return_exceptions=True)
    error = await cleanup(vm_id)
    if error:
        reason = f"stop failed: {error}"
        store.transition(vm_id, {State.STOPPING}, State.FAILED, error=reason, note=reason, kind="stop_failed")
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
        if store.transition(vm_id, LIVE, State.STOPPING):     # exactly one caller wins this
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
        error = await cleanup(vm["id"])                  # kill whatever the dead process left
        if before is State.STOPPING and error is None:
            store.transition(vm["id"], {before}, State.STOPPED, note="finished stopping after restart")
        else:
            reason = "orphaned by service restart"
            if error:
                reason += f" (cleanup also failed: {error})"
            store.transition(vm["id"], {before}, State.FAILED, error=reason, note=reason, kind="orphaned_by_restart")
        settled += 1
    return settled


async def reconcile_once() -> dict[str, list[str]]:
    """One pass. Make the host match the database. Returns the ids that it fixed.

    Order matters, because the host changes while we look:
      dead:  read the database first, then look at the host. A VM that was running when we read
             the database has had its process for a long time, so a missing process is real.
      stray: look at the host first, then read the database. A VM gets its database row before
             it gets any file or process, so a VM that is on the host is already in the database."""
    fixed: dict[str, list[str]] = {"dead": [], "stray": []}

    running = [vm["id"] for vm in store.list_by_states({State.RUNNING})]
    if running:
        alive = await driver.alive_ids()
        for vm_id in running:
            if vm_id in alive:
                continue
            reason = "microVM process died (found by the reconciler)"
            # Compare-and-set. If a delete got there first, this does nothing.
            if store.transition(vm_id, {State.RUNNING}, State.FAILED, error=reason, note=reason, kind="process_died"):
                await cleanup(vm_id)         # if this fails, the stray step below tries again
                fixed["dead"].append(vm_id)
                COUNTERS["reconciler_dead"] += 1

    on_host = await driver.known_ids()
    if on_host:
        wanted = {vm["id"] for vm in store.list_by_states(ACTIVE)}
        for vm_id in sorted(on_host - wanted):
            await cleanup(vm_id)
            fixed["stray"].append(vm_id)
            COUNTERS["reconciler_stray"] += 1
    return fixed


async def reconcile_loop(stop: asyncio.Event) -> None:
    """Run a pass every RECONCILE_INTERVAL seconds. A pass is never cut in half: the loop
    checks `stop` only between passes."""
    while True:
        try:
            await asyncio.wait_for(stop.wait(), RECONCILE_INTERVAL)
            return
        except asyncio.TimeoutError:
            pass
        try:
            fixed = await reconcile_once()
        except Exception:
            log.exception("reconcile pass failed")     # keep going: the next pass may work
        else:
            if fixed["dead"] or fixed["stray"]:
                log.warning("reconciler fixed: %s", fixed)


@asynccontextmanager
async def lifespan(_app):
    await recover()
    prepare = getattr(driver, "prepare", None)
    if prepare:
        await prepare()                                  # build or load the snapshots before the first request
    stop = asyncio.Event()
    reconciler = asyncio.create_task(reconcile_loop(stop)) if RECONCILE_INTERVAL > 0 else None
    try:
        yield
    finally:
        stop.set()
        if reconciler:
            await reconciler
        await SHELLS.close_all()                         # shells end first, then the VMs under them
        await shutdown_all()


app = FastAPI(lifespan=lifespan)

SHELLS = shell.Registry(per_vm=int(os.environ.get("SHELL_MAX_PER_VM", "4")),
                        idle_seconds=float(os.environ.get("SHELL_IDLE_SECONDS", "900")))
STATIC = Path(__file__).resolve().parent / "static"          # xterm.js and its style: the page serves them itself
STATIC_FILES = {"xterm.js": "text/javascript", "xterm.css": "text/css", "addon-fit.js": "text/javascript"}


@app.post("/vms")
async def create_vm(body: CreateVM, idempotency_key: str | None = Header(default=None)):
    # Too many VMs are starting, so a new one would wait in the restore queue until its boot times out.
    # Refuse before the insert, so the key does not keep a failure that is only a delay.
    # BOOTS is the count of accepted boots. It changes in the same step as the admission, so a burst cannot get past the limit.
    limit = getattr(driver, "max_boots", lambda _vcpus, _mem: None)(body.vcpus, body.mem_mib)
    if limit is not None and len(BOOTS) >= limit:
        COUNTERS["refused_overloaded"] += 1
        return JSONResponse({"detail": "too many VMs are starting. Retry later."}, status_code=503,
                            headers={"Retry-After": "1"})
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
        COUNTERS["refused_capacity"] += 1
        return JSONResponse({"detail": f"at capacity ({MAX_LIVE} VMs)"}, status_code=503,
                            headers={"Retry-After": "1"})

    if result is InsertResult.DUPLICATE_KEY:
        # Someone already used this key. Return THEIR vm; never boot a second one.
        existing = store.get_by_key(idempotency_key)
        if (existing["vcpus"], existing["mem_mib"]) != (body.vcpus, body.mem_mib):
            raise HTTPException(status_code=409, detail="Idempotency-Key reused with a different request")
        await wait_for_boot(existing["id"])              # first request still booting: wait for it
        current = store.get(existing["id"])
        return JSONResponse(with_net(current), status_code=502 if current["state"] == "failed" else 200)

    spawn(BOOTS, vm["id"], boot_vm(vm["id"]))
    await wait_for_boot(vm["id"])
    current = store.get(vm["id"])                        # the database is the truth, not our copy
    return JSONResponse(with_net(current), status_code=502 if current["state"] == "failed" else 201)


@app.delete("/vms/{vm_id}")
async def delete_vm(vm_id: str):
    vm = await delete_by_id(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    return vm


@app.post("/vms/{vm_id}/exec")
async def exec_vm(vm_id: str, body: ExecRequest):
    """Run a command inside a running VM. Not idempotent: every call runs the command again."""
    vm = store.get(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    if vm["state"] != State.RUNNING.value:
        raise HTTPException(status_code=409, detail=f"vm is {vm['state']}, exec needs a running vm")
    try:
        async with EXEC_GATE:                    # the timeout starts after the command gets a slot, not before
            return await driver.exec(vm_id, body.cmd, body.timeout)
    except Busy as exc:
        COUNTERS["refused_exec_busy"] += 1
        return JSONResponse({"detail": f"too many commands: {exc}. Retry later."}, status_code=503,
                            headers={"Retry-After": "1"})
    except Exception as exc:                     # the VM may be deleted or the agent unreachable
        raise HTTPException(status_code=502, detail=f"exec failed: {type(exc).__name__}: {exc}")


def with_net(vm: dict) -> dict:
    """Add the address of a running VM when the network is on. The driver owns the address: it follows from the tap."""
    info = getattr(driver, "net_info", lambda _id: None)(vm["id"]) if vm["state"] == State.RUNNING.value else None
    return {**vm, "net": info} if info else vm


@app.get("/vms")
async def list_vms(limit: int = 100, after: int = 0, states: str | None = None):
    """`states` is a comma list, for example `running,starting`. It keeps only VMs in those states."""
    wanted = [s for s in (states or "").split(",") if s]
    unknown = [s for s in wanted if s not in {st.value for st in State}]
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown state: {', '.join(unknown)}")
    vms, next_after = store.list(limit=max(1, min(limit, 1000)), after=max(0, after), states=wanted)
    return {"vms": [with_net(vm) for vm in vms], "next": next_after}


@app.get("/events")
async def list_events(limit: int = 100, after: int = 0, vm_id: str | None = None, to_state: str | None = None,
                      kind: str | None = None):
    events, next_after = store.list_events(limit=max(1, min(limit, 1000)), after=max(0, after),
                                           vm_id=vm_id, to_state=to_state, kind=kind)
    return {"events": events, "next": next_after}


@app.get("/metrics")
async def prometheus_metrics():
    return PlainTextResponse(metrics.prometheus(store, driver, COUNTERS, MAX_LIVE),
                             media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/dashboard/data")
async def dashboard_data(window: float = 3600.0):
    return metrics.dashboard_data(store, driver, COUNTERS, MAX_LIVE, window=max(1.0, window))


@app.get("/dashboard")
async def dashboard():
    return HTMLResponse(PAGE)


@app.get("/ui")
async def ui():
    return HTMLResponse(UI_PAGE)


@app.get("/static/{name}")
async def static_file(name: str):
    path = STATIC / name
    if name not in STATIC_FILES or not path.is_file():
        raise HTTPException(status_code=404, detail=f"static/{name} is not installed")
    return Response(path.read_bytes(), media_type=STATIC_FILES[name], headers={"Cache-Control": "no-cache"})


@app.websocket("/vms/{vm_id}/shell")
async def vm_shell(ws: WebSocket, vm_id: str):
    await shell.serve(ws, vm_id, SHELLS, store.get, driver)


@app.get("/charges")
async def list_charges(limit: int = 100, after: int = 0):
    charges, next_after = store.list_charges(limit=max(1, min(limit, 1000)), after=max(0, after))
    return {"charges": charges, "next": next_after}


@app.get("/charges/summary")
async def charges_summary():
    return store.charge_summary()


@app.get("/vms/{vm_id}/charge")
async def get_charge(vm_id: str):
    if store.get(vm_id) is None:
        raise HTTPException(status_code=404, detail="vm not found")
    charge = store.get_charge(vm_id)
    if charge is None:
        raise HTTPException(status_code=404, detail="no charge: the VM has not left the running state")
    return charge


@app.get("/stats")
async def stats():
    counts = store.counts()
    return {**{s.value: counts.get(s.value, 0) for s in State}, "total": sum(counts.values())}


@app.get("/vms/{vm_id}")
async def get_vm(vm_id: str):
    vm = store.get(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    return with_net(vm)
