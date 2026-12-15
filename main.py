import asyncio
import time
import uuid
from enum import Enum

from fastapi import FastAPI, HTTPException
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
    async def boot(self, vm_id: str) -> None:
        await asyncio.sleep(0.05)  # pretend to boot

    async def stop(self, vm_id: str) -> None:
        await asyncio.sleep(0.01)


VMS: dict[str, dict] = {}
driver = FakeDriver()
app = FastAPI()


def set_state(vm: dict, state: State, note: str | None = None) -> None:
    # TODO: set vm["state"], and append
    # {"state": state.value, "at": time.time(), "note": note} to vm["history"]
    ...


@app.post("/vms", status_code=201)
async def create_vm(body: CreateVM) -> dict:
    # TODO 1: build the vm dict: id (uuid4 hex), vcpus, mem_mib,
    #         state=PENDING, boot_ms=None, error=None, history=[]
    #         then record the first history entry for PENDING
    # TODO 2: set_state(STARTING)
    # TODO 3: time driver.boot(...) with time.perf_counter()
    # TODO 4: on success -> RUNNING and store boot_ms (milliseconds)
    #         on exception -> FAILED, store the error text, and
    #         return status 502 instead of 201 (hint: JSONResponse)
    # TODO 5: store it in VMS and return it
    ...


@app.get("/vms/{vm_id}")
async def get_vm(vm_id: str) -> dict:
    # TODO: return the VM, or raise HTTPException(404)
    ...
