# microVM service

A FastAPI service that boots and stops Firecracker microVMs on request and keeps the full state history of every one. `POST /vms` returns once the guest is up (or says why it failed). Retries never create a second VM, failures clean up after themselves, and a crashed service recovers on the next start.

---

## 1. Architecture

| part                  | file                      | job                                                                                                    |
| --------------------- | ------------------------- | ------------------------------------------------------------------------------------------------------ |
| API and state machine | `main.py`                 | routes, boot and stop logic, shutdown, recovery                                                        |
| Store                 | `store.py`                | SQLite: atomic insert, compare-and-set transitions, history                                            |
| Real driver           | `firecracker_driver.py`   | boots and kills Firecracker processes, runs commands in them                                           |
| Fake driver           | `FakeDriver` in `main.py` | pretends to boot, for tests and load tests                                                             |
| Fake binary           | `fake_firecracker.py`     | stands in for `firecracker` so the boot and failure paths of the real driver can be tested without KVM |
| Guest agent           | `guest/agent.py`          | runs inside the VM, executes commands and runs shells for the host over vsock                          |

The service talks to a driver through two calls, so the fake and the real one are interchangeable:

```python
await driver.boot(vm_id, vcpus, mem_mib)   # returns phase timings when the VM is up, raises if it cannot be
await driver.stop(vm_id)                   # idempotent, removes everything the VM created
await driver.exec(vm_id, cmd, timeout)     # runs a command in the guest, returns its output
```

The driver is picked at startup: `MICROVM_DRIVER=firecracker` gives the real one, anything else the fake.

### 1.1 States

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

`stopping` and `stopped` come from `DELETE` and shutdown. `stopping -> failed` is a stop that failed. `pending -> failed` happens in restart recovery. `running -> failed` happens in restart recovery and when the reconciler finds that the process died. `failed` and `stopped` are final.

Every VM carries a history of its states with timestamps. The `running` entry also carries the boot phases, so `GET /vms/<id>` shows where the time went:

```
boot phases (ms): {'copy_disk': 10, 'spawn': 1, 'socket': 5, 'configure': 1, 'instance_start': 7, 'guest_ready': 1017}
```

### 1.2 Repository

```
main.py  store.py  metrics.py  dashboard.py  ui.py  shell.py  shellwire.py  firecracker_driver.py  fake_firecracker.py  env.sh
guest/        agent.py  init.sh  build.sh   the agent, the guest's /init, and the image builder
tests/        conftest.py  test_service.py  test_failures.py  test_lifecycle.py  test_billing.py
              test_events.py  test_firecracker.py  test_exec.py  test_admission.py  test_restore.py  test_chaos.py
              test_monkey.py  test_million.py  test_ui.py  test_shell_agent.py
              test_shell_bridge.py  test_shell.py  ui_check.js
static/       xterm.js  xterm.css  addon-fit.js   the terminal of /ui (xterm.js 5.5.0 and its fit addon)
benchmarks/   common.py  run_all.py  one file per experiment
logs/benchmarks/          one log per run, plus summary.md
```

Git: edit only on the Mac. The Ubuntu VM only pulls, using a read-only deploy key (`git config core.sshCommand "ssh -i ~/.ssh/microvm_deploy -o IdentitiesOnly=yes"`, set in the repo config, not as an environment prefix). The kernel, disk images, firecracker binary, database and logs are in `.gitignore`.

---

## 2. API

| request                                                                           | success                                                                                                                                                                                    | errors                                                                                                                                   |
| --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /vms` + `Idempotency-Key` header, body `{"vcpus": 1-8, "mem_mib": 64-4096}` | `201` (`200` on a replay)                                                                                                                                                                  | `422` bad input, `409` key reused with a different body, `502` boot failed, `503` at capacity (`Retry-After: 1`)                         |
| `GET /vms/{id}`                                                                   | `200` with the VM and its history                                                                                                                                                          | `404`                                                                                                                                    |
| `GET /vms?limit=&after=&states=`                                                  | `200`, `{"vms": [...], "next": N or null}`. `states` is a comma list, for example `running,starting`                                                                                       | `422` unknown state                                                                                                                      |
| `POST /vms/{id}/exec`, body `{"cmd": "...", "timeout": 10}` (timeout 0-60 s)      | `200`, `{exit_code, stdout, stderr, timed_out, duration_ms}`                                                                                                                               | `404`, `409` VM is not `running`, `422` bad input, `502` the guest could not be reached, `503` too many commands (with `Retry-After: 1`) |
| `DELETE /vms/{id}`                                                                | `200`, the VM as `stopped`                                                                                                                                                                 | `404`                                                                                                                                    |
| `GET /stats`                                                                      | `200`, count per state                                                                                                                                                                     |                                                                                                                                          |
| `GET /vms/{id}/charge`                                                            | `200`, the charge of a VM that has run                                                                                                                                                     | `404` unknown VM, or the VM has not left `running` yet or never ran                                                                      |
| `GET /events?limit=&after=&vm_id=&to_state=&kind=`                                | `200`, `{"events": [...], "next": N or null}`                                                                                                                                              |                                                                                                                                          |
| `GET /metrics`                                                                    | `200`, Prometheus text                                                                                                                                                                     |                                                                                                                                          |
| `GET /dashboard`                                                                  | `200`, the dashboard page (HTML)                                                                                                                                                           |                                                                                                                                          |
| `GET /ui`                                                                         | `200`, the management page (HTML)                                                                                                                                                          |                                                                                                                                          |
| `WS /vms/{id}/shell?cols=&rows=`                                                  | a shell in the VM (see 4.1). Binary messages are input and output. Text messages carry `{"resize": [cols, rows]}` in and `{"exit": code}`, `{"closed": reason}` or `{"error": reason}` out | closed with `1008` and a reason: VM unknown or not `running`, too many shells on the VM, a page from another origin                      |
| `GET /static/{name}`                                                              | `200`, `xterm.js`, `xterm.css` or `addon-fit.js`                                                                                                                                           | `404` the file is not installed                                                                                                          |
| `GET /dashboard/data?window=3600`                                                 | `200`, the numbers of the dashboard as JSON                                                                                                                                                |                                                                                                                                          |
| `GET /charges?limit=&after=`                                                      | `200`, `{"charges": [...], "next": N or null}`                                                                                                                                             |                                                                                                                                          |
| `GET /charges/summary`                                                            | `200`, `{charged_vms, billed_seconds, total_micros}`                                                                                                                                       |                                                                                                                                          |

Behaviour:

- `POST` **waits** for the boot and returns a `running` VM. It does not answer `202`
- one key = one operation = one outcome. A retry with the same key returns the same VM. A failed one returns the same failure (`502`), no second boot. A fresh attempt needs a **new key**
- same key + different body = `409`
- a duplicate that arrives while the first is still booting waits for the same boot
- `DELETE` waits until the VM has stopped and is safe to repeat. Deleting a `failed` or `stopped` VM changes nothing
- a `POST` whose VM is deleted mid-boot returns the VM as `stopped`
- `exec` is not idempotent: every call runs the command again. A command that exceeds its timeout is killed with everything it started, and `timed_out` is `true`. Each of `stdout` and `stderr` is cut at 1 MiB. A failed exec does not change the VM's state
- capacity is `MAX_LIVE` (default 100). `pending`, `starting`, `running` and `stopping` count. `failed` and `stopped` do not. A replay still works when the service is full

---

## 3. How correctness is kept

### 3.1 The database is the referee

**Duplicates.** Check-then-insert races (two requests both hear "no" and both insert). A `UNIQUE` column makes only one insert win, and the loser is answered with the winner's VM:

```sql
idempotency_key TEXT UNIQUE
```

**Lost updates.** A boot finishing and a delete can happen at the same moment. If each saved its own copy, the last writer would win and a deleted VM could come back as `running`. Every state change is a **compare-and-set**: it applies only if the row still holds one of the expected states, and says whether it won:

```python
if not store.transition(vm_id, {State.PENDING}, State.STARTING):
    return                      # deleted before it began
```

The history entry is appended inside the same SQL statement, so history and state cannot disagree:

```sql
UPDATE vms SET state = ?, history = json_insert(history, '$[#]', json(?)) WHERE id = ? AND state IN (...)
```

The database is the only truth: `POST` reads the final VM back from it, not from its own copy.

**Double charges.** A VM that reached `running` has one row in `charges`, and the primary key is the VM id. The database refuses a second row, whatever the code does. The row is written in the same transaction as the move out of `running` (to `stopping` for a delete, to `failed` when the process died or the service restarted). Only one caller wins that compare-and-set, so only one caller writes the charge. If the write fails, the state change is rolled back too. A VM that never reached `running` has no charge: a failed boot, or a delete during the boot, is free.

- billed seconds = seconds from the `running` entry of the history to the move out of `running`, rounded up, at least 1
- amount = billed seconds x (vcpus x price per vCPU-second + mem_mib x price per MiB-second). The prices are whole numbers in millionths of a currency unit (`PRICE_VCPU_SECOND_MICROS`, `PRICE_MIB_SECOND_MICROS` in `store.py`, placeholders). Money is never a float
- a service restart ends the `running` VMs it finds (3.4). They ran, so they are charged, with the reason `died`

**Capacity.** The count of occupied VMs and the insert run in one `BEGIN IMMEDIATE` transaction, so two writers cannot both take the last slot, also with several workers on one database file.

### 3.2 Who waits for whom

`BOOTS` and `STOPS` map a VM id to the task doing that work. The database decides who owns the work, and these maps let everyone else wait on the owner's task. A duplicate `POST` waits on the boot. A second `DELETE` waits on the stop. A delete cancels a boot in progress first. Waiters use `asyncio.shield`, so a client that hangs up does not abort the boot.

### 3.3 Failures

| situation                                                                 | result                                                                          |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| boot exceeds `BOOT_TIMEOUT`                                               | `failed`, process killed, files removed                                         |
| firecracker rejects a request, exits early, or the guest never gets ready | `failed`, with firecracker's own message and the console tail                   |
| cleanup fails after a failed boot                                         | `failed`, error ends `(cleanup also failed: ...)` so a possible leak is visible |
| stop fails                                                                | `failed`, `stop failed: ...`                                                    |
| a late boot finishes after a delete                                       | ignored, it cannot revive the VM                                                |

Any failed or timed-out boot is followed by `driver.stop()`, because a real boot has already made a process and a disk copy by then.

### 3.4 Shutdown and restart recovery

On exit every VM that still holds something on the host is stopped, including ones mid-boot. At startup, any VM not in a final state belongs to a dead process, so what it left behind is removed:

| found at startup                 | becomes                                    |
| -------------------------------- | ------------------------------------------ |
| `pending`, `starting`, `running` | `failed`, `orphaned by service restart`    |
| `stopping`                       | `stopped`                                  |
| cleanup fails                    | `failed`, error says `cleanup also failed` |

Dead VMs stop counting against capacity.

### 3.4.1 Reconciler

The database says what should exist. The host says what does exist. A background task compares them every `RECONCILE_INTERVAL` seconds and fixes the difference:

| found                                                                                 | action                                                      |
| ------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| a `running` VM whose process is gone                                                  | `running -> failed`, `microVM process died`, files removed  |
| a process or file with no `pending`, `starting`, `running` or `stopping` VM behind it | killed or removed (this also retries a cleanup that failed) |

The state change is a compare-and-set, so a `DELETE` at the same moment wins or loses cleanly. The pass reads the database before the host for the first check, and the host before the database for the second, so a VM that is being created is never taken for a stray. The work folder belongs to the driver: it removes `<id>.sock`, `.ext4`, `.pid` and `.vsock*` files that no active VM owns. It does not remove log files.

### 3.4.2 Events, metrics and the dashboard

Every change of state writes one row to `events` in the same transaction as the change (and the creation of a VM writes the first). If the event cannot be written, the state does not change. So the events of a VM always name the same states as its history, and the dashboard cannot disagree with the VMs.

An event has the VM, the time, the old and the new state, a `note`, and for a boot the `boot_ms` and the `phases`. A change to `failed` always has a `kind`:

| kind                  | meaning                                                                |
| --------------------- | ---------------------------------------------------------------------- |
| `boot_failed`         | the driver raised an error during the boot                             |
| `boot_timeout`        | the boot took longer than `BOOT_TIMEOUT`                               |
| `process_died`        | the reconciler found a running VM without its process                  |
| `orphaned_by_restart` | the service restarted while the VM was not finished                    |
| `stop_failed`         | the cleanup failed while the VM was stopping                           |
| `unknown`             | a failure without a kind. This is a bug in the code that failed the VM |

`/dashboard` shows, and refreshes every 2 seconds: the VMs by state, the slots in use, boot time p50, p95, p99 and max of the last 1000 boots with the same percentiles for each phase, failures by kind (last hour and all time), the last 20 failures with their notes, the charges, and the restore queue. When the service does not answer, the page says so. It is read-only and has no login: do not expose it. The page has no external script or font, and writes server text as text, so a note cannot add markup.

`/ui` is the management page. It lists the live VMs, creates VMs (1 to 20 at a time, each click with its own `Idempotency-Key`, kept for every retry after a `503` or a lost answer), stops a VM (second click confirms), and opens a terminal in a running VM. It uses only the API above. It writes server text as text and loads xterm.js from `/static`, never from another site.

`/metrics` has the same numbers in the Prometheus text format: `microvm_vms{state}`, `microvm_failures_total{kind}`, `microvm_transitions_total{to_state}`, `microvm_boot_ms{quantile}`, `microvm_phase_ms{phase}`, the charge totals, `microvm_refused_total{reason}`, `microvm_reconciler_fixed_total{kind}` and the restore queue. The refused and reconciler counts are kept in memory and restart at zero with the service. Everything else comes from the database.

### 3.5 Storage

Three tables: `vms` (one row per VM, with its history as JSON), `charges` (one row per VM that ran) and `events` (one row per change of state). The code uses plain SQL and compare-and-set only, so a move to Postgres changes the connection layer and the JSON functions, not the rules.

SQLite in WAL mode with `synchronous=NORMAL`: no wait for the disk on every commit. A power cut can lose the last few transactions but cannot corrupt the file. `GET /vms` uses keyset pagination on `rowid`, so pages have no gaps or repeats even while rows are inserted.

---

## 4. The real driver

`firecracker_driver.py` boots one VM like this, and times each step:

| phase            | what happens                                                                                                                 |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `copy_disk`      | copy the base rootfs to `<workdir>/<id>.ext4`. Every VM needs its own writable disk                                          |
| `spawn`          | start `firecracker --api-sock <workdir>/<id>.sock` in its own session, write `<id>.pid`                                      |
| `socket`         | wait for the API socket to appear                                                                                            |
| `configure`      | `PUT /machine-config`, `/boot-source`, `/drives/rootfs`. Each answers `204`, anything else raises with firecracker's message |
| `instance_start` | `PUT /actions {"action_type": "InstanceStart"}`                                                                              |
| `guest_ready`    | wait until the guest console prints the ready marker                                                                         |

With `MICROVM_VSOCK=1`, `configure` also sends `PUT /vsock` (`guest_cid` 3, `uds_path` `<workdir>/<id>.vsock`).

**Readiness.** The only signal from the guest is its serial console, which firecracker writes to its stdout. A reader task drains that pipe for the VM's whole life and searches a rolling 8 KB buffer for the marker, because text arrives in pieces of any size, even one character at a time.

**Stop.** SIGTERM, then SIGKILL, then the socket, disk, pid file and log are removed. If the service itself crashed, a new driver finds the old process from the pid file (or by searching `/proc`) and checks that its command line names that VM's socket before killing it, so a recycled pid is never killed.

**Exec.** Firecracker exposes the guest's vsock device as a unix socket on the host. `exec()` connects to `<id>.vsock`, sends `CONNECT 5000` (the agent's port), then one JSON line `{"cmd", "timeout"}` and reads one JSON line back: `{exit_code, stdout, stderr, timed_out}`. One connection serves one command. In the guest, `agent.py` runs `sh -c <cmd>` in its own process group (so a timeout kills everything the command started), cuts each stream at 1 MiB, and handles connections in parallel threads. The exit code is `128 + signal` if the command was killed. The agent is PID 1 (`init` ends with `exec python3 /agent.py`), so if it crashes the VM exits instead of lingering without a way in. It prints the ready marker only once it is listening, so a `running` VM can run commands.

**VM ids** become part of file names, so they must match `^[A-Za-z0-9_-]{1,64}$`. This stops an id from escaping the work directory.

### 4.1 Shell

A shell is a second mode of the same vsock port. `shell()` connects as `exec()` does, then sends the line `{"shell": {"cols": 80, "rows": 24}}` and waits for `{"shell": "ok"}`. After that both sides send frames until the shell ends. A frame is one type byte, a 4-byte big-endian length and the payload. The host sends `DATA` (input) and `RESIZE` (cols and rows as two 16-bit numbers). The agent sends `DATA` (output) and `EXIT` (the exit code as a signed 32-bit number). Frames carry resize in-band because a raw byte stream cannot.

In the guest, the agent opens a pseudo-terminal, starts `sh -l` in its own session with the terminal as its controlling terminal, and runs one `select` loop over the connection and the terminal. So Ctrl-C reaches the foreground job, and programs such as `vim` and `top` get a real terminal (`TERM=xterm-256color`). When the host closes the connection, the agent sends the shell `SIGHUP` and then kills every process of its session, including jobs started with `&` (they have their own process group, so the group alone would miss them).

`shell.py` is the WebSocket side. It copies bytes both ways and closes the shell when the browser leaves, the shell exits, the VM ends the connection, or nothing has moved for `SHELL_IDLE_SECONDS`. It refuses an unknown VM, a VM that is not `running`, and a fifth shell on one VM, and it says why in an `{"error"}` message. A WebSocket from a page of another origin is refused before it is accepted, because browsers do not apply the same-origin rule to WebSockets. At shutdown the shells close first, then the VMs. A shell is not a state of a VM, so it writes no event. It writes a log line when it opens and when it closes. Billing is not affected: a VM is charged while it is `running`.

The terminal in the page is xterm.js 5.5.0 with its fit addon. The service serves the three files from `static/` itself. Put them there once:

```
mkdir -p static && cd static
curl -LO https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.js
curl -LO https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.css
curl -LO https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.js
```

The image needs the new agent: rebuild it with `guest/build.sh` after any change to `guest/agent.py`.

### 4.2 Configuration

Read from the environment of the shell that starts uvicorn. They live in `env.sh` and get `source`d every time, because exports are lost in a new terminal.

| env var                          | default                                               | meaning                                                                                                                                                     |
| -------------------------------- | ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MICROVM_DRIVER`                 | fake                                                  | `firecracker` for real VMs                                                                                                                                  |
| `FIRECRACKER_BIN`                | `firecracker`                                         | full path of the binary                                                                                                                                     |
| `MICROVM_KERNEL`                 | required                                              | the `vmlinux` file                                                                                                                                          |
| `MICROVM_ROOTFS`                 | required                                              | the base disk, copied for every VM                                                                                                                          |
| `MICROVM_WORKDIR`                | `/tmp/microvm`                                        | per-VM files. Must be on real disk, not a RAM disk                                                                                                          |
| `MICROVM_BOOT_ARGS`              | `keep_bootcon console=ttyS0 reboot=k panic=1`         | kernel arguments                                                                                                                                            |
| `MICROVM_READY_MARKER`           | `microvm-ready` with `MICROVM_VSOCK=1`, else `login:` | console text meaning the guest is up. The agent image prints `microvm-ready`                                                                                |
| `MICROVM_READY_TIMEOUT`          | `10`                                                  | seconds to wait for the marker                                                                                                                              |
| `MICROVM_WAIT_FOR`               | `console`                                             | `started` returns as soon as `InstanceStart` is accepted                                                                                                    |
| `MICROVM_DISK`                   | `copy`                                                | `cp` uses a sparse `cp`. Use it with snapshots: the copy of every VM and of the base disk then takes far less space                                         |
| `MICROVM_KEEP_LOGS`              | `0`                                                   | `1` keeps each VM's console in `<workdir>/<id>.log`                                                                                                         |
| `MICROVM_VSOCK`                  | `0`                                                   | `1` adds a vsock device to every VM. Needed for `exec`, with an image built by `guest/build.sh`                                                             |
| `MICROVM_SNAPSHOT_SIZES`         | empty                                                 | sizes that start from a snapshot, as `<vcpus>x<mem_mib>`, for example `1x128`. Empty means every VM boots cold. Needs `MICROVM_VSOCK=1` and the agent image |
| `MICROVM_RESTORE_CONCURRENCY`    | `3`                                                   | restores that run at the same time. The others wait                                                                                                         |
| `MICROVM_RESTORE_QUEUE`          | `32`                                                  | restores allowed to wait. Beyond that `POST /vms` returns 503 with `Retry-After: 1`                                                                         |
| `BOOT_TIMEOUT`                   | `5`                                                   | service-side limit in seconds. Must be above the ready timeout                                                                                              |
| `MAX_LIVE`                       | `100`                                                 | VMs allowed at once                                                                                                                                         |
| `MAX_CONCURRENT_EXEC`            | `6`                                                   | commands that run at once, over all VMs. Set it to the host CPU count. The others wait                                                                      |
| `MAX_EXEC_WAITING`               | `256`                                                 | commands allowed to wait. Beyond that `POST /vms/{id}/exec` returns 503 with `Retry-After: 1`                                                               |
| `SHELL_MAX_PER_VM`               | `4`                                                   | shells open on one VM at once                                                                                                                               |
| `SHELL_IDLE_SECONDS`             | `900`                                                 | a shell with no input and no output for this long is closed                                                                                                 |
| `RECONCILE_INTERVAL`             | `5`                                                   | seconds between reconciler passes. `0` turns it off                                                                                                         |
| `MICROVM_DB`                     | `microvm.db`                                          | sqlite file                                                                                                                                                 |
| `FAKE_LATENCY`, `FAKE_FAIL_RATE` | `0.05`, `0`                                           | fake driver boot time and failure fraction                                                                                                                  |

Values used for the measurements below: ready timeout `30`, `BOOT_TIMEOUT` `40`, minimal image, `MICROVM_READY_MARKER=microvm-ready`, `MICROVM_BOOT_ARGS="console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"`.

---

## 5. Host and guest setup

### 5.1 Host

Firecracker needs `/dev/kvm`. On Apple Silicon this works inside a UTM VM created with **Apple Virtualization** (Virtualize, Linux, tick _Use Apple Virtualization_, Ubuntu Server 24.04 **arm64**), which needs an M3 or newer chip and macOS 15 or newer.

```bash
sudo dmesg | grep -iE 'kvm|EL2|EL1'
ls -l /dev/kvm
```

| dmesg says                                                             | meaning                                                       |
| ---------------------------------------------------------------------- | ------------------------------------------------------------- |
| `All CPU(s) started at EL2` + `Hyp nVHE mode initialized successfully` | working, `/dev/kvm` exists                                    |
| `All CPU(s) started at EL1` + `HYP mode not available`                 | nested virtualization is off (QEMU backend, or an M1/M2 chip) |

The user running firecracker needs access to `/dev/kvm`. Add it to the `kvm` group (`sudo usermod -aG kvm $USER`, then log in again). Access that comes only from a console session's ACL disappears when that session ends.

```bash
sudo apt-get install -y curl jq squashfs-tools e2fsprogs
# firecracker binary for this architecture
ARCH="$(uname -m)"; release_url="https://github.com/firecracker-microvm/firecracker/releases"
latest=$(basename $(curl -fsSLI -o /dev/null -w %{url_effective} ${release_url}/latest))
curl -L ${release_url}/download/${latest}/firecracker-${latest}-${ARCH}.tgz | tar -xz
mv release-${latest}-${ARCH}/firecracker-${latest}-${ARCH} firecracker
```

### 5.2 Guest images

A microVM needs a kernel (`vmlinux`) and a root disk (ext4). Firecracker's CI publishes both:

```bash
BASE=https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261209-90f750c9a2cf-0/aarch64
curl -fLO $BASE/vmlinux-6.1.188
curl -fLO $BASE/ubuntu-24.04.squashfs
```

The squashfs is read-only, so it is converted to ext4:

```bash
sudo unsquashfs -d squashfs-root ubuntu-24.04.squashfs
sudo chown -R root:root squashfs-root
truncate -s 1G ubuntu-24.04.ext4
sudo mkfs.ext4 -d squashfs-root -F ubuntu-24.04.ext4
```

**Minimal image (no agent).** The full Ubuntu image starts systemd and takes seconds. The minimal image holds a static `busybox` and one script, `/init`, run by the kernel through `init=/init`:

```sh
#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null
exec </dev/console >/dev/console 2>&1
echo "microvm-ready"
while true; do sleep 1000; done
```

The sleep loop is required: if `/init` exits, the kernel panics. The `mount: devtmpfs ... busy` message is harmless. It is built without root from a folder holding `busybox` and `init`:

```bash
truncate -s 64M ~/minimal.ext4
mkfs.ext4 -F -q -d ~/rootfs-min -E root_owner=0:0 ~/minimal.ext4
```

**Agent image.** `guest/build.sh` builds the image from a recipe: it downloads a pinned Alpine Linux root filesystem (version in `ALPINE`, checksum verified), installs `python3` into it with `apk` inside a chroot, adds `guest/agent.py` and `guest/init.sh`, and writes an ext4 file. It needs root for the chroot and network for the downloads:

```bash
sudo guest/build.sh ~/agent.ext4        # about 128 MB image, SIZE_MB changes it
```

`guest/init.sh` mounts the pseudo filesystems and starts the agent. The kernel must have vsock built in (`CONFIG_VIRTIO_VSOCKETS=y`): `strings vmlinux-6.1.188 | grep -i vsock` shows `af_vsock` and `virtio_transport` if it does. Then:

```bash
export MICROVM_ROOTFS=~/agent.ext4 MICROVM_VSOCK=1 MICROVM_READY_MARKER=microvm-ready
curl -X POST localhost:8000/vms/<id>/exec -H 'content-type: application/json' -d '{"cmd": "cat /etc/os-release; uname -r"}'
```

`quiet loglevel=0` in the boot arguments matters: printing kernel messages over the serial console cost a third of the Ubuntu boot time.

### 5.3 Running

```bash
uv sync
source env.sh
uv run uvicorn main:app --port 8000
curl -X POST localhost:8000/vms -H 'Idempotency-Key: demo-1' -H 'content-type: application/json' -d '{"vcpus":1,"mem_mib":128}'
```

If `boot_ms` is around 50 and there is no `boot phases` note, the service is running on the fake driver: `MICROVM_DRIVER` was not exported in that shell.

---

## 6. Testing

```bash
uv run pytest                                # 83 tests without KVM in about 10 seconds. With `/dev/kvm` and the agent image settings, the real-VM tests run too
MILLION_N=20000 uv run pytest -m slow -s     # rehearsal
uv run pytest -m slow -s                     # one million VM lifecycles
```

**Continuous integration.** `.github/workflows/ci.yml` runs `uv run pytest` on every push to `main` and on every pull request, on an x64 and an Arm runner. The runners have no agent image and no `RUN_CHAOS`, so the real-VM tests, the chaos tests and the monkey skip themselves. The VM tests run on the Ubuntu VM before a merge.

| file                   | covers                                                                                                                                                                                                                                                                                                                                                                                               |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_service.py`      | create, get, list, validation, duplicate storms (one VM and one boot per key), a duplicate arriving mid-boot, key reuse with a different body, failure replay, restart, the database rejecting duplicate keys                                                                                                                                                                                        |
| `test_failures.py`     | hung boots, failed boots, failed cleanup, a late boot after a failure, no leaks under mixed success, failure and hangs                                                                                                                                                                                                                                                                               |
| `test_lifecycle.py`    | delete (idempotent, concurrent, mid-boot, racing the end of a boot), capacity under a race, shutdown, recovery                                                                                                                                                                                                                                                                                       |
| `test_firecracker.py`  | the real driver against the fake binary: a failure at each request, missing kernel or binary, early exit, missing socket, silent guest, cancelled boot, orphans with and without a pid file, recycled pid, console text arriving one character at a time, then POST, GET and DELETE through the service with a real process behind it                                                                |
| `test_exec.py`         | the endpoint's rules (404, 409, 422, 502) against the fake driver, then **real microVMs** (skipped without `/dev/kvm` and the agent image settings): output and exit codes, that it is the guest and not the host, a timeout killing the whole process group, the 1 MiB cap, parallel commands, two VMs not sharing a disk, files removed on stop, and a full POST, exec, DELETE through the service |
| `test_billing.py`      | the charge rules against the fake driver: one charge per VM that ran, a started second billed, fifty concurrent deletes, a failed boot and a delete during boot free, a dead VM and a restart charged once, the charge and the state change rolling back together, the database refusing a second row, twenty threads racing for one charge, paging and summary                                      |
| `test_events.py`       | the event of every state change and its kind for each way to fail, the event and the state change rolling back together, paging and filters, percentiles, the dashboard numbers against `/stats`, the window, the refused and reconciler counters, the format of `/metrics` line by line, and that the page has no external address and never writes server text as HTML                             |
| `test_ui.py`           | the state filter of `GET /vms`, the static files, and that the management page has no external address, never writes server text as HTML, makes its key without `randomUUID` (which needs HTTPS), and, when `node` is installed, that its script has no syntax error and works against a fake terminal and WebSocket (`ui_check.js`)                                                                 |
| `test_shell_agent.py`  | the guest agent's shell on the host with a real pseudo-terminal: input and output, the exit code, the first size and a resize, Ctrl-C, input in single bytes, 3 MB of output, the shell and its jobs ending when the host leaves, a bad frame, and an ordinary command on the same agent                                                                                                             |
| `test_shell_bridge.py` | `shell.py` with the real agent behind a socket pair: input, output, size, bad messages, exit, a browser or a VM leaving, the idle limit, the origin check, the reasons for a refusal, the limit per VM and shutdown                                                                                                                                                                                  |
| `test_admission.py`    | the limit on concurrent commands: at most N run, the rest wait, a full line is refused, a slot is freed after an error or a cancel, and the endpoint answers 503 with a counter. `test_exec.py` also checks it with real commands in a real VM                                                                                                                                                       |
| `test_shell.py`        | the shell through real uvicorn and a real VM (needs `websockets`, the new agent image): output, resize, Ctrl-C, the shell ending in the guest when the browser leaves, a deleted VM, an unknown VM, a page from another origin                                                                                                                                                                       |
| `test_restore.py`      | start from a snapshot, against real VMs: speed, isolation, parallel restores, cleanup, one build. The 503 rule runs without a VM                                                                                                                                                                                                                                                                     |
| `test_chaos.py`        | faults from outside, against real VMs (run with `RUN_CHAOS=1` and the 128 MB agent image): the service killed with `kill -9` mid-boot and restarted, Firecracker killed during boot, a full disk during the copy, Firecracker killed while running, a healthy VM left alone, a stray process killed. Each test checks the host for leaks afterwards                                                  |
| `test_monkey.py`       | a seeded random mix of creates, replays, deletes, execs, process kills and service kills. At the end it checks the host, the history, that every running VM answers, that every VM that ran has exactly one charge, and that the events of every VM match its history                                                                                                                                |
| `test_load.py`         | the load test (6.1). `-m slow`, real VMs, `RUN_CHAOS=1`                                                                                                                                                                                                                                                                                                                                              |
| `test_load_helpers.py` | the checks of the load test, without VMs: the client that retries a 503, and the audit, which must see each kind of damage that the tests do to a good database                                                                                                                                                                                                                                      |
| `test_million.py`      | one million create-and-delete cycles                                                                                                                                                                                                                                                                                                                                                                 |

`fake_firecracker.py` creates the socket, answers the same requests, rejects what the real one rejects and prints a boot log ending in a login prompt. Its mode is set with `FAKE_FC_MODE`: `ok`, `fail:<path>`, `exit_early`, `no_socket`, `no_ready`, `slow_chars`, `slow_api:<ms>`. The driver's own code (spawning, sockets, HTTP, disk copies, killing) runs for real, only the hypervisor is fake. The tests build their own launcher script for it, so they do not depend on the executable bit.

The tests were checked by breaking the code on purpose: removing cleanup, the timeout, the compare-and-set, the capacity check or the process kill each made the matching tests fail.

---

### 6.1 Load test

`tests/test_load.py` starts the real service with snapshots and puts `LOAD_VMS` (default 100) real VMs through these phases:

| phase      | what happens                                                                      | what it proves                                                                                                                 |
| ---------- | --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| ramp       | N clients create N VMs at once                                                    | the queue and the 503 answers work: clients retry with the same key and all N VMs start                                        |
| liveness   | every VM runs a command that writes its own id to the same file and reads it back | each VM answers, and no two VMs share a disk                                                                                   |
| probe      | one VM at a time runs a command, then all VMs run one again at once               | nothing is asserted. It separates a slow first command from slowness caused by many VMs working together (`probe` in the JSON) |
| flush      | every VM runs `sync` at the same time                                             | nothing is asserted. The report shows how long a flush takes when many VMs write at once (`flush` in the JSON)                 |
| duplicates | 30 keys sent again, four at a time, then one key with another body                | the same VM comes back every time, no new VM, `409` for the other body                                                         |
| kills      | 10% of the Firecracker processes get `kill -9`                                    | the reconciler fails them as `process_died`, replacements start                                                                |
| churn      | 20% of the VMs are deleted by three callers each while as many are created        | deletes are idempotent, freed slots are reused                                                                                 |
| crash      | the service gets `kill -9` in the middle of a wave of creates, then restarts      | no microVM or file is left, every VM that ran is charged                                                                       |
| again      | N VMs after the restart, then `SIGTERM`                                           | the service works after recovery and the shutdown stops every VM                                                               |
| audit      | the database file is read again, without the service                              | see below                                                                                                                      |

The test does not take the service's word. Two checks come from outside. The clients keep their own record of every VM that they saw `running`: each of these must have a charge. The audit reads the database file with its own rules and reports anything wrong:

- a VM that is not finished, or a step that is not allowed
- events that differ from the history
- a failure without one of the five kinds, or without a note
- a VM that ran and has no charge, or a VM that never ran and has one
- an amount that is not what the rule gives
- a file left in the work folder

The ramp, the kills, the crash and the shutdown also check the host: no process or file without a VM. A failed assertion prints the first failure events with their kind and note: the dashboard's answer to what broke. At the end the test writes `logs/load/load_<N>_<time>.json` with the ramp time, the latency of the clients, the refused requests, the boot phases, the failures by kind, the charges and the result of the audit.

```bash
source env.sh
free -m; df -h ~                                   # the test guesses 64 MiB of memory and disk per VM
RUN_CHAOS=1 MICROVM_ROOTFS=~/agent.ext4 LOAD_VMS=20 uv run pytest -m slow tests/test_load.py -s --basetemp=$HOME/pt
RUN_CHAOS=1 MICROVM_ROOTFS=~/agent.ext4 uv run pytest -m slow tests/test_load.py -s --basetemp=$HOME/pt
```

The test skips, with the numbers, when the host has less memory or disk than the guess. `LOAD_FORCE=1` runs it anyway. To try other restore limits, set `MICROVM_RESTORE_CONCURRENCY` and `MICROVM_RESTORE_QUEUE` in the shell. The test passes them to the service.

A restart ends every running VM: the VM processes belong to the service that started them, so recovery stops them and marks them `failed` with the kind `orphaned_by_restart`. The crash phase checks that this is clean. It does not check that the VMs survive.

---

## 7. Performance

### 7.1 Boot time

Median, in milliseconds, nested virtualization on an M3 Pro. Launch = spawn + socket + configure + start.

| run                               | copy_disk | launch | guest_ready | total  |
| --------------------------------- | --------- | ------ | ----------- | ------ |
| Ubuntu image, default boot args   | 722       | 29     | 9,506       | 10,309 |
| Ubuntu image + `quiet loglevel=0` | 625       | 25     | 6,347       | 6,929  |
| 64 MB minimal image + `quiet`     | 113       | 47     | 919         | 1,076  |

The first real boot took 13.7 s. "Running" here means the guest's `/init` printed the ready marker, measured from the start of the boot to that line. It does not include the HTTP request itself.

### 7.2 Where `guest_ready` goes

`benchmarks/kernel_vs_init.py` boots an image whose `/init` prints `/proc/uptime` at three points. Median of 10 boots:

| part                                       | ms  | share |
| ------------------------------------------ | --- | ----- |
| kernel, until `/init` starts               | 605 | 72%   |
| `/init` itself (20 ms of it is the mounts) | 30  | 4%    |
| outside the guest clock                    | 208 | 25%   |
| `guest_ready`                              | 844 |       |

"Outside" is what the guest clock cannot see: early boot before timekeeping starts, firecracker finishing guest setup, and the console text reaching the service. The stamps have 10 ms resolution.

### 7.3 Experiments

Each idea has its own file in `benchmarks/`, writing a log to `logs/benchmarks/` and a row to `summary.md`. `run_all.py` runs them in order with the control first and last. 2 warm-up boots and 10 measured per run. Total boot time, median in ms, from two full passes:

| experiment                          | pass 1 | pass 2 |
| ----------------------------------- | ------ | ------ |
| `control` (64 MB image, base args)  | 953    | 1,120  |
| `image_16mb_journal`                | 1,007  | 1,015  |
| `image_16mb_no_journal`             | 1,078  | 1,061  |
| `mitigations_off`                   | 979    | 1,032  |
| `trust_cpu` (`random.trust_cpu=on`) | 986    | 1,046  |
| `mitigations_and_trust_cpu`         | 1,009  | 1,034  |
| `mem_128`                           | 1,127  | 1,000  |
| `control_again`                     | 1,076  | 1,049  |

None of them is a measurable gain. The identical control gave 953, 1,076, 1,120 and 1,049, a spread of 167 ms that is wider than the spread of every experiment. `mem_128` was the slowest in one pass and the fastest in the next. The smaller image copies faster, but the copy time follows the OS cache, not the file size. Compare parts within a run, not totals across runs.

### 7.4 Load test

1,000,000 create-then-delete lifecycles, fake driver, 200 concurrent workers, on a 2-core machine. This measures the control plane only, not real VMs.

```
total time        386 s   (2,590 create+delete cycles/s)
create latency    p50=42 ms  p99=72 ms
delete latency    p50=31 ms  p99=55 ms
GET by id         p99=0.09 ms   (at 1,000,000 rows)
peak memory       109 MB        database size 430 MB
```

Throughput stayed flat from 5k to 1M and nothing leaked. The 42 ms is queueing, one core is the limit. The capacity check counts occupying VMs on every create. Throughput fell from about 3,700 to 2,200 creates/s going from 5k to 20k VMs running at once. That is fine under a cap of 100.

### 7.5 Snapshot restore

**Why restore is needed.** A normal boot cannot get under 500 ms here. The fastest image takes about 1,080 ms, and the agent image takes 1,600 to 1,850 ms. The kernel alone takes about 600 ms (7.2). Restore skips both the kernel boot and `/init`: a new Firecracker process loads the saved memory and CPU state of a VM that has already booted, and the VM continues where it was paused.

`benchmarks/snapshot_restore.py` boots one VM from the agent image, pauses it, saves its state (`PUT /snapshot/create`) and copies its disk. It then restores it 12 times (2 warm-up) and times each phase until the agent answers over vsock. Run it with `--cold` to drop the page cache before each restore.

```bash
MICROVM_ROOTFS=~/agent.ext4 uv run python benchmarks/snapshot_restore.py --cold
```

Median, in milliseconds, 10 measured restores, nested virtualization on an M3 Pro, 1 vcpu and 128 MiB:

| phase                                     | warm cache | cold cache |
| ----------------------------------------- | ---------- | ---------- |
| copy the disk                             | 36.5       | 24.4       |
| start Firecracker (process to API socket) | 2.7        | 3.5        |
| `snapshot/load`                           | 5.4        | 9.4        |
| first command answered by the agent       | 304.5      | 298.3      |
| **total**                                 | **351.6**  | **335.4**  |

All 10 restores were under 500 ms in every run (slowest 387 ms). A normal boot of the same image took 1,633 to 1,857 ms. After dropping the cache, the first restore of one run took 550 ms, so a restore after a long idle time can be slower. The page cache must hold the memory file.

**The open question.** The first command takes 298 ms, 89% of the total. The other phases add up to about 40 ms.

**Hypothesis: lazy memory loading.** After a restore the guest memory is mapped from the snapshot file. Each page is read the first time the guest touches it. Under nested virtualization each such fault should be expensive. The benchmark reads the page-fault counter of the Firecracker process around each command.

| observation                        | result                                                                  |
| ---------------------------------- | ----------------------------------------------------------------------- |
| attempts before the agent answered | always 1: the guest was reachable at once, so this is not a retry delay |
| first command                      | 298 ms, about 1,080 page faults (4 MB)                                  |
| the next three commands            | 43 ms each, about 24 faults each                                        |
| a command in a normally booted VM  | 3.3 to 3.6 ms from the third command (38 and 17 ms for the first two)   |
| warm cache against cold cache      | about the same, so disk reads are not the cause                         |

**Verdict: partly supported.** If every fault cost the same, 1,080 faults in 298 ms is at most 276 µs per fault. That is high, but possible when virtualization runs inside a virtual machine. The later commands do not fit: 24 faults at that price is 7 ms, and they take 43 ms, against 3.4 ms in a VM that booted normally. So page faults explain some of the first command, not all of it, and something else keeps a restored guest slow for more than one command. The fault counter also misses slow accesses that need no page fault in the Firecracker process.

**No fix is applied yet.** The next measurement splits the first command into three times: connecting to the vsock socket, the guest's `OK` reply to `CONNECT` (guest kernel), and the reply to the command (the Python agent).

| result                                            | meaning                                            | fix to try                                                              |
| ------------------------------------------------- | -------------------------------------------------- | ----------------------------------------------------------------------- |
| the `OK` reply is slow                            | the cost is in the guest kernel after the resume   | look at guest timers and the vsock reset event                          |
| the `OK` reply is fast, the command reply is slow | the cost is in the agent (threads, `fork`, `exec`) | start commands with fewer pages touched, or measure a lighter agent     |
| faults dominate after all                         | memory loading is the cost                         | the `Uffd` memory backend, with a helper that loads pages ahead of time |

Total restore time is already under the 500 ms goal, so a fix is an optimisation, not a requirement.

**Not in the service yet (now in 7.7).** The benchmark restores one VM at a time from fixed file paths. The service still boots cold. Before it can restore:

- each VM needs its own disk file and vsock socket path (the snapshot remembers the paths it was made with)
- a snapshot fixes the vcpus and memory, so there is one snapshot per size and other sizes still boot cold
- the memory file must stay in the page cache, or the first restore after idle takes about 550 ms
- the snapshot must be rebuilt when the image or the Firecracker binary changes

### 7.6 Parallel clones

The scale version needs many VMs at once. A snapshot remembers one disk path and one vsock path, so two restores from it would share both. `benchmarks/parallel_clones.py` tests how to give each clone its own, whether the clones stay isolated, and what a burst of restores costs.

**How a clone gets its own disk and vsock.** Firecracker 1.18.0 accepts `vsock_override` in `PUT /snapshot/load`. It rejects `drive_overrides`, although one guide mentions it: the error message lists the accepted fields. What works:

1. Copy the base disk to a file for the clone.
2. Start a new Firecracker process. Load the snapshot with `resume_vm: false` and `vsock_override` set to the clone's socket path. The snapshot's original disk path must exist at this moment.
3. Swap the disk with `PATCH /drives/rootfs` and `path_on_host`.
4. Resume with `PATCH /vm` and `{"state": "Resumed"}`.

**Isolation passes.** One clone wrote a file and read it back. A second clone from the same snapshot did not see the file. The checksum of the shared base disk did not change.

**Results.** Median, in milliseconds, 6 CPUs, 1 vcpu and 128 MiB per clone. "Ready" is `snapshot/load` plus the first answer from the agent.

| clones at once | wall time | copy_disk | ready | clones per second |
| -------------- | --------- | --------- | ----- | ----------------- |
| 1              | 358       | 17        | 340   | 2.8               |
| 4              | 1,325     | 176       | 1,117 | 3.0               |
| 8              | 2,834     | 162       | 2,292 | 2.8               |
| 16             | 8,329     | 396       | 7,272 | 1.9               |

Four clones at once do not take 340 ms each. They take about 3 times as long, so the work is close to serial. Throughput stays at about 3 clones per second up to 8 clones, then falls at 16.

**What was ruled out.**

| suspect                              | test                                              | result                                                                                                                                                |
| ------------------------------------ | ------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| the disk                             | `vmstat` during the bursts; the copy phase        | `wa` stays at 0. The copy is 5% of the time at 16 clones                                                                                              |
| one memory file shared by all clones | each clone gets its own copy (`--private-memory`) | no change: ready 1,093 ms at 4 clones and 2,165 ms at 8, against 1,117 and 2,292                                                                      |
| too few CPUs                         | `vmstat`                                          | at 8 and 16 clones the CPUs are full (idle 0, guest time 80 to 91%). At 4 clones they appear about half idle, and the clones are still 3 times slower |

What remains is a shared resource in the nested virtualization layer (the benchmark runs Firecracker inside a UTM virtual machine on an M3). This is by elimination. It is not proven. To prove it, run the same burst on a host without nested virtualization.

**What it means for the service.**

- Bound the number of concurrent restores, and queue the rest. A request that waits for a slot costs less than every request slowing down together: 16 at once gave 8 s each.
- Keep a warm pool of restored VMs, refilled at the sustainable rate of about 3 per second on this machine.
- Do not copy the memory file for each VM. It costs 745 ms of copying at 8 clones and gains nothing.
- The disk copy grows too, from 17 ms to 400 ms at 16 clones. Copy-on-write disks are the next step.
- Keep the numbers in this section as "this machine". Real hardware may give a different limit.

### 7.7 Restore in the service

With `MICROVM_SNAPSHOT_SIZES=1x128` the driver starts a VM of that size from a snapshot. Any other size boots cold, as before.

- **Build.** At startup the driver boots one VM, waits for its agent, pauses it and saves its state, memory and disk to `<workdir>/snapshots/<key>/`. The `ready` file is written last. A folder without it is a build that did not finish, and the driver builds it again.
- **Key.** The folder name is a hash of the Firecracker version, the kernel and image (path, size, modification time), the boot arguments, the ready marker and the size. If one changes, the driver builds a new snapshot. Old folders stay on disk.
- **Restore.** Phases: `queue`, `copy_disk`, `spawn`, `socket`, `restore`, `guest_ready`. The driver loads the snapshot with the VM paused, points the drive at the VM's own disk copy, then resumes it. The VM is ready when its agent answers a command, because a restored VM prints nothing at the console.
- **Limit on parallel restores.** 7.6 shows that a burst of restores is slower per VM than the same restores one after the other. `MICROVM_RESTORE_CONCURRENCY` restores run and the others wait in `queue`. `boot_ms` includes that wait.
- **Overload.** When `MICROVM_RESTORE_QUEUE` restores already wait, `POST /vms` returns 503 with `Retry-After: 1`. The service does this before it stores the request, so the key stays free.
- **Failure.** If the build fails, the driver logs the reason and boots that size cold. A restore that fails is a failed boot like any other: the key replays the failure.
- **Memory file.** The driver reads it once at startup to keep it in the page cache (7.5).

Not done yet: a copy-on-write disk (the disk copy still takes 24 ms for the agent image), a pool of VMs restored in advance, and more than one snapshot per size. A crash of the service during a build can leave the build's Firecracker process running. The reconciler does not look in the snapshot folder.

**Disk and memory limit the VM count, not only boot time.** Every restored VM has its own disk file, and its memory grows as the guest touches pages. The files below count against the disk. On a RAM disk such as the 2.2 GB `/tmp` here they count against RAM too.

| Resource                              | One VM (128 MiB, agent image)         | 100 VMs       |
| ------------------------------------- | ------------------------------------- | ------------- |
| disk, full copy (`MICROVM_DISK=copy`) | 128 MB                                | 12.8 GB       |
| disk, sparse copy (`MICROVM_DISK=cp`) | a few MB to tens of MB                | much less     |
| disk, copy-on-write (not built yet)   | only the blocks the VM writes         | very little   |
| memory                                | grows with use, up to 128 MiB         | up to 12.8 GB |
| snapshot, once                        | 128 MiB memory file, 128 MB base disk | same          |

Found while running `test_restore.py`: eight runs left test folders in `/tmp`, each with a snapshot (about 256 MB), and then `Disk quota exceeded` stopped the copies. What follows from it:

- put `MICROVM_WORKDIR` on a real disk, and run the tests with `--basetemp=$HOME/pt`
- use `MICROVM_DISK=cp` with snapshots until copy-on-write disks exist. The snapshot build uses the same setting
- set `MAX_LIVE` from the free disk and RAM of the host. It is only a count today (see the limits)
- `tests/test_restore.py` uses the sparse copy and starts at most six VMs at once, so a small disk still passes

Tests: `tests/test_restore.py` (real VMs). It checks the median start time under 500 ms, isolation between restored VMs, six restores at once, cleanup after `stop`, and that the snapshot is built once.

---

## 8. Troubleshooting

Every failure appears in the `POST` response (`error`) and in the VM's history.

| error or symptom                                          | cause                                                                                             |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `cannot start : Permission denied`                        | `FIRECRACKER_BIN` is empty or wrong in that shell                                                 |
| `copying the disk failed: No such file`                   | a placeholder path left in `MICROVM_ROOTFS`                                                       |
| `Disk quota exceeded`                                     | `MICROVM_WORKDIR` is on a RAM disk (`/tmp` here is 2.2 GB)                                        |
| `guest never printed '...' within Ns`                     | the boot is slower than `MICROVM_READY_TIMEOUT`, or the marker does not match what `/init` prints |
| `kernel file cannot be opened: No such file or directory` | wrong kernel path. Relative paths resolve from where firecracker was started                      |
| `Unable to create the virtio block device`                | the rootfs file does not exist                                                                    |
| `Error creating KVM object: Permission denied`            | the user cannot open `/dev/kvm` (see 5.1)                                                         |
| the same failure again after fixing the cause             | a failed key replays its failure: retry with a new key                                            |
| `boot_ms` about 50, no `boot phases` note                 | running on the fake driver                                                                        |

Purge everything: stop the service, kill leftover `firecracker` processes, delete `microvm.db*` and the contents of `MICROVM_WORKDIR`.

---

## 9. Limits

- inside a VM you can run commands (`exec`), but there is no file transfer and no network. The busybox-only image has no agent: `exec` needs an image from `guest/build.sh` and `MICROVM_VSOCK=1`
- the agent runs commands as root inside the guest with no resource limits (no memory or process cap per command). The VM boundary is the isolation
- orphaned processes inside a guest are never reaped: fine for short-lived VMs
- one service process: `BOOTS` and `STOPS` are in memory. The database still prevents a double create, but a duplicate arriving mid-boot on another worker would not wait for the first
- the capacity check is a `COUNT(*)` over the VMs that hold a slot, not over all VMs. Measured on a sandbox: about 25 µs with 100 occupied VMs (also with a million finished rows), and about 2.7 ms with 100,000. A boot takes over 1,000 ms, so this does not matter at the target size
- `DELETE` on a `failed` VM does not retry its cleanup. The reconciler retries it at the next pass
- every worker would run the reconciler. This is safe (compare-and-set) but wasteful. A leader lease fixes it
- a reconciler pass scans `/proc` once, so it grows with the number of processes on the host
- a service restart ends every running VM. The service does not take over the microVMs of the process that died
- the `events` table only grows. There is no retention: a job that deletes old events is needed for a service that runs for months. The dashboard reads the last 1000 boots and 20 failures, so it stays fast
- the dashboard has no login. Put it behind the network, a proxy, or add authentication before it leaves a private network
- the charges are written, but nothing pays them. There is no invoice, no currency, no rate by plan, and the prices are placeholders
- `MAX_LIVE` is a count. It does not check the host's memory, CPU or free disk. 100 VMs with full disk copies need about 12.8 GB of disk (7.7)
- boot is about 1 s on the nested setup, of which the kernel is about 600 ms
- a restore needs `MICROVM_SNAPSHOT_SIZES` (7.7) and covers only the sizes listed there. Other sizes boot cold, so `POST /vms` takes 1 to 2 s for them
- real VMs have been run one at a time, not 100 at once
- no metrics endpoint or dashboard: boot phases exist only in each VM's history

## License

MIT License. See `LICENSE`. Copyright 2026 Harshith Ashok.
