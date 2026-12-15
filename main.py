import asyncio
import time
import uuid
from enum import Enum

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field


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
        self.fail_next = False  # flip to True to test the failure path

    async def boot(self, vm_id: str) -> None:
        await asyncio.sleep(0.05)  # pretend to boot
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated boot failure")

    async def stop(self, vm_id: str) -> None:
        await asyncio.sleep(0.01)


VMS: dict[str, dict] = {}
driver = FakeDriver()
app = FastAPI()


def set_state(vm: dict, state: State, note: str | None = None) -> None:
    """The only place a VM's state changes"""
    vm["state"] = state.value
    vm["history"].append(
        {"state": state.value, "at": time.time(), "note": note})


@app.post("/vms")
async def create_vm(body: CreateVM):
    vm = {
        "id": uuid.uuid4().hex[:12],
        "vcpus": body.vcpus,
        "mem_mib": body.mem_mib,
        "state": None,
        "boot_ms": None,
        "error": None,
        "history": [],
    }
    set_state(vm, State.PENDING)
    VMS[vm["id"]] = vm

    set_state(vm, State.STARTING)
    started = time.perf_counter()
    try:
        await driver.boot(vm["id"])
    except Exception as exc:
        vm["error"] = f"{type(exc).__name__}: {exc}"
        set_state(vm, State.FAILED, vm["error"])
        return JSONResponse(vm, status_code=502)

    vm["boot_ms"] = round((time.perf_counter() - started) * 1000, 1)
    set_state(vm, State.RUNNING)
    return JSONResponse(vm, status_code=201)


@app.get("/vms/{vm_id}")
async def get_vm(vm_id: str):
    vm = VMS.get(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail="vm not found")
    return vm


@app.get("/vms")
async def get_vms():
    return VMS
