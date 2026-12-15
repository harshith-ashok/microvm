# Setting Up firecracker VM

---

## 1. Setting up the VM

> [!NOTE]
> use **Apple Virtualization** on top of _UTM_ for second-layer virtualization to work. Needs an M3 or newer chip and macOS 15 or newer.

Create the VM with: Virtualize -> Linux -> tick _Use Apple Virtualization_ -> Ubuntu Server 24.04 **arm64** ISO.

```bash
sudo dmesg | grep -iE 'kvm|EL2|EL1'
ls -l /dev/kvm
```

This checks for: 1. Existing support for `/dev/kvm` 2. kvm support for something like `kvm [1]: Hyp mode initialized successfully`

| dmesg says | meaning |
| --- | --- |
| `All CPU(s) started at EL2` + `Hyp nVHE mode initialized successfully` | working, `/dev/kvm` exists |
| `All CPU(s) started at EL1` + `HYP mode not available` | nested virtualization is off. VM was created with the QEMU backend, or the chip is M1/M2 |

---

## 2. Setting up firecracker

Pre requisites

```bash
sudo apt-get update && sudo apt-get install -y curl jq squashfs-tools e2fsprogs
[ -r /dev/kvm ] && [ -w /dev/kvm ] && echo OK || echo FAIL
```

Download firecracker binary

```bash
ARCH="$(uname -m)"

release_url="https://github.com/firecracker-microvm/firecracker/releases"

latest=$(basename $(curl -fsSLI -o /dev/null -w %{url_effective} ${release_url}/latest))

curl -L ${release_url}/download/${latest}/firecracker-${latest}-${ARCH}.tgz | tar -xz

mv release-${latest}-$(uname -m)/firecracker-${latest}-${ARCH} firecracker

./firecracker --version
```

`ARCH="$(uname -m)"` -> to download relevant binary based on system architecture

### 2.1 Install the Ubuntu, VMlinux images from aws

```bash
BASE=https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261209-90f750c9a2cf-0/aarch64
curl -fLO $BASE/vmlinux-6.1.188
curl -fLO $BASE/ubuntu-24.04.squashfs
```

`squashfs` is set to read-only by default so it needs to be converted to `ext4`

```bash
sudo unsquashfs -d squashfs-root ubuntu-24.04.squashfs
sudo chown -R root:root squashfs-root
truncate -s 1G ubuntu-24.04.ext4
sudo mkfs.ext4 -d squashfs-root -F ubuntu-24.04.ext4
ls -lh vmlinux-6.1.188 ubuntu-24.04.ext4
```

use

```bash
sudo ./firecracker --api-sock /tmp/firecracker.socket
```

to start the server

> [!IMPORTANT]
> Ensure you remove the socket before continuing with this
> `sudo rm -f /tmp/firecracker.socket`

---

## 3. Examples requests

_to be run while socket is open_

> [!IMPORTANT]
> every request must return `204 No Content` (nothing printed). Check this before sending the next one. A failed request still lets the next one through.

### 3.1 export the variables

```bash
KERNEL=./vmlinux-6.1.188
ROOTFS=./ubuntu-24.04.ext4
```

### 3.2 PUT /boot-source

_add VM parameter for kernel path_

```bash
sudo curl -X PUT --unix-socket /tmp/firecracker.socket \
  --data "{\"kernel_image_path\": \"$KERNEL\", \"boot_args\": \"keep_bootcon console=ttyS0 reboot=k panic=1\"}" \
  http://localhost/boot-source
```

`console=ttyS0` -> kernel output on the serial port, `reboot=k` -> why `reboot` inside the VM exits firecracker, `panic=1` -> reboot 1s after a crash instead of hanging

### 3.3 PUT /drives/rootfs

_attach virtual disk to the host_

```bash
sudo curl -X PUT --unix-socket /tmp/firecracker.socket \
  --data "{\"drive_id\": \"rootfs\", \"path_on_host\": \"$ROOTFS\", \"is_root_device\": true, \"is_read_only\": false}" \
  http://localhost/drives/rootfs
```

The disk is writable, so **every VM needs its own copy of the file**.

### 3.4 PUT /actions

_Main command to start boot sequence_

```bash
sudo curl -X PUT --unix-socket /tmp/firecracker.socket \
  --data '{"action_type": "InstanceStart"}' http://localhost/actions
```

Config is locked after this. To stop by hand: `reboot` inside the VM, or Ctrl+C the server. Console login: `root` / `root`.
`/machine-config` is skipped here (defaults), the service sets `vcpus` and `mem_mib` per VM.

### 3.5 Errors seen

| error | cause |
| --- | --- |
| `kernel file cannot be opened: No such file or directory` | wrong path (or the `$KERNEL` variable was never set). Relative paths resolve from the folder firecracker was started in |
| `Unable to create the virtio block device ... No such file or directory` | the `.ext4` disk was never built |
| `InstanceStart` returns 204 but the boot stops after `crng init done` | started with no root drive. Kernel boots, has nothing to mount |

---

## 4. Verify MicroVM

_check boot time_

```log
root@ubuntu-fc-uvm:~# systemd-analyze
Startup finished in 2.096s (kernel) + 8.433s (userspace) = 10.529s
graphical.target reached after 8.314s in userspace.
```

> [!NOTE]
> This is a full Ubuntu with systemd, so 10.5s is far from the 500 ms target. The 500 ms target needs a decision on what "running" means (`InstanceStart` accepted vs guest actually booted). Nested virtualization likely inflates the kernel time too (not measured).

---

# Architecture for VM
```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> starting
    starting --> running
    starting --> failed
    running --> stopping
    stopping --> stopped
    pending --> stopping
    starting --> stopping
    stopping --> failed
    pending --> failed
    running --> failed
```

`stopping` and `stopped` come from `DELETE` and shutdown. `stopping -> failed` is a stop that failed. `pending -> failed` and `running -> failed` only happen in restart recovery. `failed` and `stopped` are final.

---

## 5. Project setup

```bash
uv init microvm && cd microvm
uv add fastapi "uvicorn[standard]"
uv add --dev pytest
uv run uvicorn main:app --reload
```

`uv.lock` is committed so the Mac and the VM run the same dependencies. **Edit only on the Mac**, the VM only pulls.

`.gitignore` -> the kernel, disk, binary and database stay out of git:

```
.venv/
*.db
vmlinux-*
*.squashfs
*.ext4
squashfs-root/
firecracker
*.socket
```

On the VM, a read-only deploy key (repo Settings -> Deploy keys):

```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/microvm_deploy
git config core.sshCommand "ssh -i ~/.ssh/microvm_deploy -o IdentitiesOnly=yes"
```

> [!IMPORTANT]
> use `git config core.sshCommand`, not a `GIT_SSH_COMMAND=` prefix. The prefix only applies to that one command, so a later `git pull` fails with `Permission denied (publickey)`.

---

## 6. The service

Fake driver for now, the real firecracker driver is Step 9.

| request | success | errors |
| --- | --- | --- |
| `POST /vms` + `Idempotency-Key` header | `201` (`200` on a replay) | `422` bad input, `409` key reused with a different body, `502` boot failed, `503` at capacity (`Retry-After: 1`) |
| `GET /vms/{id}` | `200` | `404` |
| `DELETE /vms/{id}` | `200` (returns the VM as `stopped`) | `404` |
| `GET /vms?limit=&after=` | `200` | |
| `GET /stats` | `200` | |

### 6.1 Decisions

- `POST` **waits** for the boot and returns a `running` VM (passes both a "POST then check" test and a "POST then poll" test)
- one key = one operation = one outcome. A retry with the same key returns the **same VM**, a failed one returns the same failure (`502`), no second boot
- a fresh attempt needs a **new key**
- same key + different body = `409`
- a duplicate that arrives while the first is still booting waits for the same boot
- `DELETE` waits until the VM has stopped, safe to repeat. Deleting a `failed` or `stopped` VM changes nothing
- a `POST` whose VM is deleted mid-boot returns the VM as `stopped`, not `stopping`
- capacity is `MAX_LIVE` (default 100). `pending`, `starting`, `running` and `stopping` count, `failed` and `stopped` do not. A replay still works when the service is full

### 6.2 State history

Every VM carries a timeline. The history entry is added inside the same SQL statement that changes the state, so nothing is missed and two writers cannot overwrite each other:

```python
store.transition(vm_id, {State.STARTING}, State.RUNNING, boot_ms=boot_ms)
```

```sql
history = json_insert(history, '$[#]', json(?))
```

```json
"history": [{"state": "pending"}, {"state": "starting"}, {"state": "running"}]
```

### 6.3 Duplicates

The database is the referee, not the code. Check-then-insert races (both requests hear "no" and both insert). A `UNIQUE` column makes only one insert win:

```sql
idempotency_key TEXT UNIQUE
```

```python
if result is InsertResult.DUPLICATE_KEY:     # key already taken
    existing = store.get_by_key(idempotency_key)
```

`BOOTS` keeps the boots in progress so a duplicate can wait on the same one.

### 6.4 The lost update

Two things can change a VM at the same moment (a boot finishing and a delete). If each saves its own copy unconditionally, the last writer wins: the delete writes `stopping`, then the boot writes `running` over it. The database says running, the VM is gone.

Every state change is a **compare-and-set**: it only applies if the database still holds one of the states expected, and says whether it won:

```python
if not store.transition(vm_id, {State.PENDING}, State.STARTING):
    return                      # deleted before it began
```

The database is the only truth. `POST` reads the final VM back from it, not from its own copy.

### 6.5 Config

| env var | default | |
| --- | --- | --- |
| `BOOT_TIMEOUT` | `5` | seconds before a boot is given up on |
| `MAX_LIVE` | `100` | VMs allowed at once |
| `MICROVM_DB` | `microvm.db` | sqlite file |
| `FAKE_LATENCY` | `0.05` | fake driver boot time (seconds) |
| `FAKE_FAIL_RATE` | `0` | fake driver, fraction of boots that fail |

---

## 7. Failures

- **timeout** -> `asyncio.wait_for(driver.boot(...), BOOT_TIMEOUT)`
- **cleanup** -> any failure or timeout calls `driver.stop()` before the VM is marked `failed`. A real boot has already made a process and a disk copy by then
- **cleanup fails too** -> still `failed`, the error says `cleanup also failed` (a possible leak is visible, not hidden)
- **a late boot cannot revive a failed VM**
- `stop()` must be safe to call twice

```python
await asyncio.wait_for(driver.boot(vm_id), BOOT_TIMEOUT)
```

A **leak** = anything left on the host that does not belong to a running VM. The fake driver tracks this in `driver.resources`.

---

## 8. Delete, shutdown and recovery

### 8.1 Delete

One stop per VM. Whoever asks while a stop is under way waits for that same stop:

```python
if store.transition(vm_id, LIVE, State.STOPPING):    # exactly one caller wins
    task = spawn(STOPS, vm_id, stop_vm(vm_id))
```

`stop_vm` cancels the boot first if the VM is still booting, then calls `driver.stop()`. If the stop fails the VM ends `failed` with `stop failed: ...`.

### 8.2 Graceful shutdown

On exit every VM that still holds something on the host is stopped, including ones mid-boot:

```python
@asynccontextmanager
async def lifespan(_app):
    await recover()
    try:
        yield
    finally:
        await shutdown_all()
```

### 8.3 Restart recovery

Runs at startup. A VM that is not in a final state belongs to a process that died, and the new process cannot adopt it, so what it left behind is removed:

| found at startup | becomes |
| --- | --- |
| `pending`, `starting`, `running` | `failed`, error `orphaned by service restart` |
| `stopping` | `stopped` (the stop it was doing is finished) |
| cleanup fails | `failed`, error says `cleanup also failed` |

Dead VMs stop counting against capacity.

> [!NOTE]
> `DELETE` on a `failed` VM does not retry its cleanup, so a VM that failed with `cleanup also failed` stays that way. Not built yet.

---

## 9. Tests

```
tests/
  conftest.py        in-process client, fresh db + driver per test
  test_service.py    behaviour + the stress scenarios
  test_failures.py   hangs, failed boots, failed cleanup, leaks
  test_lifecycle.py  delete, capacity, shutdown, recovery
  test_million.py    1M VM load test (marked slow)
```

```bash
uv run pytest                                # 45 fast tests, ~5 seconds
MILLION_N=20000 uv run pytest -m slow -s     # rehearsal
uv run pytest -m slow -s                     # the full million
```

| scenario | what is asserted |
| --- | --- |
| 100 distinct creates | 100 unique VMs, 100 boots |
| duplicate storm (30 keys x 10) | one VM and one boot per key, one `201` per key |
| duplicate while first is booting | waits, same id, one boot |
| same key, different body | `409`, no extra boot |
| failed boot, retry same key | same failure, no second boot |
| hung boot | times out, returns fast, nothing left behind |
| cleanup fails | still `failed`, error says so |
| 150 creates with failures + hangs | resources on the host == running VMs only |
| delete | `stopped`, history `pending, starting, running, stopping, stopped`, host clean |
| delete twice / 10 at once | one stop, every call `200` |
| delete mid-boot | the waiting `POST` returns `stopped`, never `running`, host clean |
| **delete racing the end of a boot** (60 rounds) | final state always `stopped`, `running` never appears after `stopping` |
| capacity (30 creates, cap 10) | 10 x `201`, 20 x `503` with `Retry-After`, 10 boots |
| replay when full | `200`, new key `503` |
| delete / failed boot | frees capacity |
| shutdown (20 running + 10 booting) | all `stopped`, host clean |
| recovery | one VM per non-final state settled as in 8.3, final ones untouched |
| lifespan | recovers on the way in, stops everything on the way out |
| restart | state survives |

> [!NOTE]
> The tests were checked by breaking the code on purpose. Removing the cleanup failed 5 tests, removing the timeout made the run hang, an unconditional state write failed the delete race, no capacity check failed the capacity race, no cleanup in recovery failed the recovery test, and a `POST` that does not wait for a stop failed the delete-mid-boot test.

---

## 10. Load test result

_1,000,000 VM lifecycles (create then delete), fake driver, 200 concurrent workers, 2-core cloud sandbox. Not real VMs._

```
total time        386 s   (2,590 create+delete cycles/s)
create latency    p50=42 ms  p99=72 ms
delete latency    p50=31 ms  p99=55 ms
GET by id         p99=0.09 ms   (at 1,000,000 rows)
replay by key     p99=0.11 ms
peak memory       109 MB   (was 42 MB)
database size     430 MB
```

- throughput stayed flat from 5k to 1M, and nothing leaked across a million cycles
- the 42 ms is queueing (200 in flight), one request is well under a millisecond of work. One CPU core is the limit
- lookups stay under a millisecond because of the primary key and the `UNIQUE` index

What the test forced:

1. `GET /vms` is paginated (`limit`, `after`). Listing a million VMs in one response is hundreds of MB
2. SQLite runs in WAL mode (no wait for the disk on every commit). A power cut can lose the last few transactions but cannot corrupt the file
3. The capacity check counts live VMs on every create, and SQLite cannot count in constant time. Throughput fell from about 3,700 to 2,200 creates/s going from 5k to 20k VMs **running at once**. Fine under a cap of 100, bad with a million running. So the test creates and deletes each VM

```python
self.db.execute("PRAGMA journal_mode=WAL")
self.db.execute("PRAGMA synchronous=NORMAL")
```

> [!NOTE]
> One process only. With several workers the in-memory `BOOTS` and `STOPS` maps are not shared. The database still prevents a double create, but a duplicate arriving mid-boot on another worker would not wait for the first.

---

## 11. Status

- [x] Step 3: boot one VM by hand
- [x] Step 4: states and API design
- [x] Step 5: `POST /vms`, `GET /vms/{id}`
- [x] Step 6: SQLite, idempotency, pagination, pytest suite, 1M test
- [x] Step 7: boot timeout, cleanup, leak tests
- [x] Step 8: `DELETE`, graceful shutdown, restart recovery, capacity cap
- [ ] Step 9: real firecracker driver (same 4 requests, from Python)
- [ ] Step 10: measure and reach the 500 ms (per-VM disk copy is the first suspect)
- [ ] README and design doc
- [ ] Scale version: 100 real VMs, dashboard
