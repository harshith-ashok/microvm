# microVM service

A FastAPI service that boots and stops Firecracker microVMs on request and keeps the full state history of every one. `POST /vms` returns once the guest is up, or says why it failed. A retry never creates a second VM, a failure cleans up after itself, and a crashed service recovers on the next start. A VM can run commands, give a shell in the browser, and have a network.

It runs on arm64 (a UTM VM on an Apple M3 Pro) and on x86_64 (a Dell with native KVM). Section 7 compares the two, section 8 lists what changes between them.

Measured on the x86_64 host with native KVM (24 CPUs), 100 VMs of 1 vCPU and 128 MiB, from a snapshot, with the network on:

|                                                                                | result                                                                                       |
| ------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------- |
| 100 VMs running                                                                | **1.8 s** (55 VMs per second)                                                                |
| from request to a running VM                                                   | p50 **210 to 256 ms**, p99 **about 590 ms**, with the wait in the queue included             |
| a command in each of the 100 VMs                                               | p50 **2 ms**, max 12 to 20 ms                                                                |
| a restored guest answers                                                       | **8 ms** after the resume (305 ms on the nested arm64 host)                                  |
| under the load test's faults (service `kill -9`, 10% of the VMs killed, churn) | audit **clean**: no double charge, no leaked process or file, every VM that ran charged once |
| tests                                                                          | **264 passing**, including real VMs, chaos tests and 12 network tests                        |

What it does:

- **Correct under retries and crashes.** One `Idempotency-Key` gives one VM and one outcome, also for 100 clients at once. The database decides every state change, a reconciler repairs the difference between the database and the host, and a restart recovers cleanly.
- **Fast and honest under load.** VMs restore from a snapshot. When too many are starting, the service answers `503` with `Retry-After` before it stores anything, so a retry is safe.
- **Usable.** `exec` and a shell in the browser, a VM network with a firewall (VMs cannot reach the host or the LAN), a dashboard that shows what broke and why, and Prometheus metrics.
- **Checked the hard way.** An audit reads the database without the service. Tests were broken on purpose to prove they fail. Every number here comes from a run on real hardware, with the logs in `logs/`.

---

## 1. Architecture

| part                     | file                                             | job                                                                                  |
| ------------------------ | ------------------------------------------------ | ------------------------------------------------------------------------------------ |
| API and state machine    | `main.py`                                        | routes, boot and stop logic, shutdown, recovery                                      |
| Store                    | `store.py`                                       | SQLite: atomic insert, compare-and-set transitions, history, charges, events         |
| Real driver              | `firecracker_driver.py`                          | boots and kills Firecracker processes, restores snapshots, runs commands             |
| Fake driver, fake binary | `FakeDriver` in `main.py`, `fake_firecracker.py` | tests without KVM. The fake binary lets the real driver's boot and failure paths run |
| Guest agent              | `guest/agent.py`                                 | runs in the VM, executes commands and shells for the host over vsock                 |
| Network                  | `network.py`, `net/`                             | tap pool, addresses, guest setup script, firewall rules                              |
| Limits                   | `admission.py`                                   | the line for concurrent commands                                                     |
| Pages                    | `dashboard.py`, `ui.py`, `shell.py`, `static/`   | dashboard, management page, terminal                                                 |
| Metrics                  | `metrics.py`                                     | numbers for the dashboard and `/metrics`                                             |

The service talks to a driver through three calls, so the fake and the real one are interchangeable:

```python
await driver.boot(vm_id, vcpus, mem_mib)   # returns phase timings when the VM is up, raises if it cannot be
await driver.stop(vm_id)                   # idempotent, removes everything the VM created
await driver.exec(vm_id, cmd, timeout)     # runs a command in the guest, returns its output
```

`MICROVM_DRIVER=firecracker` picks the real driver. Anything else gives the fake one.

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

`stopping` and `stopped` come from `DELETE` and shutdown. `stopping -> failed` is a stop that failed. `pending -> failed` and `running -> failed` happen in restart recovery. `running -> failed` also happens when the reconciler finds a dead process. `failed` and `stopped` are final.

Every VM has a history of states with timestamps. The `running` entry carries the boot phases, so `GET /vms/<id>` shows where the time went:

```
boot phases (ms): {'queue': 159, 'copy_disk': 16, 'spawn': 1, 'socket': 5, 'restore': 6, 'guest_ready': 8, 'network': 17}
```

### 1.2 Repository

```
main.py  store.py  metrics.py  dashboard.py  ui.py  shell.py  shellwire.py  admission.py
network.py  firecracker_driver.py  fake_firecracker.py  env.sh
guest/        agent.py  init.sh  build.sh      the agent, the guest's /init, the image builder
net/          setup.sh  teardown.sh            bridge, tap pool and firewall (4.3)
deploy/       microvm-net.service              runs net/setup.sh at boot
tests/        one file per area (6)
benchmarks/   common.py  run_all.py  one file per experiment
logs/         benchmarks/  load/               one log per run, summary.md, load reports
static/       xterm.js  xterm.css  addon-fit.js    the terminal (xterm.js 5.5.0 and its fit addon)
setup_x86_linux.md                              setup of an x86_64 Linux host
```

Git: edit only on the Mac. The Linux hosts only pull, with a read-only deploy key. The kernel, disk images, firecracker binary, database and run logs stay out of git (`.gitignore`). Host settings live in a file outside the repo (`~/env.microvm.sh` on the Dell). `env.sh` shows which variables to set.

---

## 2. API

| request                                                                           | success                                                                        | errors                                                                                                                                |
| --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /vms` + `Idempotency-Key` header, body `{"vcpus": 1-8, "mem_mib": 64-4096}` | `201` (`200` on a replay)                                                      | `422` bad input, `409` key reused with another body, `502` boot failed, `503` at capacity or too many VMs starting (`Retry-After: 1`) |
| `GET /vms/{id}`                                                                   | `200`, the VM and its history. A `running` VM has `net` when the network is on | `404`                                                                                                                                 |
| `GET /vms?limit=&after=&states=`                                                  | `200`, `{"vms": [...], "next": N or null}`. `states` is a comma list           | `422` unknown state                                                                                                                   |
| `POST /vms/{id}/exec`, `{"cmd": "...", "timeout": 10}` (0-60 s)                   | `200`, `{exit_code, stdout, stderr, timed_out, duration_ms}`                   | `404`, `409` not `running`, `422`, `502` guest unreachable, `503` too many commands                                                   |
| `DELETE /vms/{id}`                                                                | `200`, the VM as `stopped`                                                     | `404`                                                                                                                                 |
| `WS /vms/{id}/shell?cols=&rows=`                                                  | a shell in the VM (4.1)                                                        | closed with `1008` and a reason                                                                                                       |
| `GET /stats`                                                                      | count per state                                                                |                                                                                                                                       |
| `GET /vms/{id}/charge`, `/charges`, `/charges/summary`                            | the charge of a VM that ran, all charges, the totals                           | `404`                                                                                                                                 |
| `GET /events?limit=&after=&vm_id=&to_state=&kind=`                                | `{"events": [...], "next": N or null}`                                         |                                                                                                                                       |
| `GET /metrics`                                                                    | Prometheus text                                                                |                                                                                                                                       |
| `GET /dashboard`, `/dashboard/data?window=3600`, `/ui`, `/static/{name}`          | the pages and their data                                                       |                                                                                                                                       |

- `POST` **waits** for the boot and returns a `running` VM. It does not answer `202`
- one key = one operation = one outcome. A retry returns the same VM. A failed boot returns the same failure (`502`) and boots nothing. A new attempt needs a **new key**. The same key with another body is `409`
- a duplicate that arrives during a boot waits for the same boot
- `DELETE` waits until the VM has stopped and is safe to repeat. A `POST` whose VM is deleted mid-boot returns it as `stopped`
- `exec` is not idempotent. A command over its timeout is killed with everything it started, and `timed_out` is `true`. `stdout` and `stderr` are cut at 1 MiB. A failed exec does not change the VM's state
- `MAX_LIVE` (default 100) counts `pending`, `starting`, `running` and `stopping`. A replay still works when the service is full

---

## 3. How correctness is kept

### 3.1 The database is the referee

**Duplicates.** Two requests can both see "no such key" and both insert. A `UNIQUE` column lets one insert win, and the loser gets the winner's VM:

```sql
idempotency_key TEXT UNIQUE
```

**Lost updates.** A boot finishing and a delete can happen together. Every state change is a **compare-and-set**: it applies only if the row still holds an expected state, and says whether it won. The history entry and the event row are written in the same statement or transaction, so state, history and events cannot disagree:

```python
if not store.transition(vm_id, {State.PENDING}, State.STARTING):
    return                      # deleted before it began
```

`POST` reads the final VM back from the database, not from its own copy.

**Double charges.** A VM that reached `running` gets one row in `charges`. The primary key is the VM id, so the database refuses a second row. The row is written in the same transaction as the move out of `running`. Only one caller wins that compare-and-set, so only one writes the charge. A VM that never ran is free.

- billed seconds: from the `running` entry to the move out of `running`, rounded up, at least 1
- amount: billed seconds x (vcpus x price per vCPU-second + mem_mib x price per MiB-second), in whole millionths of a currency unit. The prices in `store.py` are placeholders. Money is never a float
- a service restart ends the `running` VMs it finds. They ran, so they are charged

**Capacity.** The count and the insert run in one `BEGIN IMMEDIATE` transaction, so two writers cannot take the last slot.

### 3.2 Who waits for whom

`BOOTS` and `STOPS` map a VM id to the task that does the work. The database decides who owns the work. Everyone else waits on that task, through `asyncio.shield`, so a client that hangs up does not abort a boot. A delete cancels a boot in progress first.

### 3.3 Failures

| situation                                                                 | result                                                    |
| ------------------------------------------------------------------------- | --------------------------------------------------------- |
| boot exceeds `BOOT_TIMEOUT`                                               | `failed`, process killed, files removed                   |
| firecracker rejects a request, exits early, or the guest never gets ready | `failed`, with firecracker's message and the console tail |
| cleanup fails after a failed boot                                         | `failed`, the error ends `(cleanup also failed: ...)`     |
| stop fails                                                                | `failed`, `stop failed: ...`                              |
| a late boot finishes after a delete                                       | ignored                                                   |

Every failed boot is followed by `driver.stop()`, because a real boot has already made a process and a disk copy.

### 3.4 Shutdown, restart and the reconciler

On exit the service stops every VM that holds something on the host, including ones mid-boot. At startup any VM not in a final state belongs to a dead process:

| found at startup                 | becomes                                                                                                                        |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `pending`, `starting`, `running` | `failed`, `orphaned by service restart` (kind `orphaned_by_restart`). The service does not take over the VMs of a dead process |
| `stopping`                       | `stopped`                                                                                                                      |

The database says what should exist and the host says what does exist. A background task compares them every `RECONCILE_INTERVAL` seconds:

| found                                         | action                                                                |
| --------------------------------------------- | --------------------------------------------------------------------- |
| a `running` VM whose process is gone          | `failed`, `microVM process died` (kind `process_died`), files removed |
| a process or file with no active VM behind it | killed or removed. This also retries a failed cleanup                 |

The pass reads the database before the host for the first check and the host before the database for the second, so a VM that is being created is never taken for a stray. The work folder belongs to the driver. The reconciler does not remove log files or the `snapshots` folder.

### 3.5 Events, metrics, dashboard

Every change of state writes one row to `events`, in the same transaction. A row has the VM, the time, the old and new state, a `note`, and for a boot the `boot_ms` and `phases`. A change to `failed` always has a `kind`: `boot_failed`, `boot_timeout`, `process_died`, `orphaned_by_restart`, `stop_failed`, or `unknown` (a bug in the code that failed the VM).

- `/dashboard` refreshes every 2 s: VMs by state, slots, boot time p50/p95/p99/max of the last 1000 boots with the same per phase, failures by kind, the last 20 failures with notes, the charges, the restore queue, and the refused requests by reason. It is read-only, has no login and loads nothing from outside. **Do not expose it.**
- `/ui` lists live VMs with their address, creates 1 to 20 VMs (each click has its own `Idempotency-Key`, reused for every retry), stops a VM (second click confirms) and opens a terminal. It uses only the API above.
- `/metrics` has the same numbers: `microvm_vms{state}`, `microvm_failures_total{kind}`, `microvm_transitions_total{to_state}`, `microvm_boot_ms{quantile}`, `microvm_phase_ms{phase}`, charge totals, `microvm_refused_total{reason}`, `microvm_reconciler_fixed_total{kind}` and the restore queue. The refused and reconciler counts live in memory and restart at zero.

### 3.6 Storage

Three tables: `vms` (history as JSON), `charges`, `events`. The code uses plain SQL and compare-and-set only, so Postgres would change the connection layer and the JSON functions, not the rules. SQLite runs in WAL mode with `synchronous=NORMAL`: a power cut can lose the last few transactions but cannot corrupt the file. `GET /vms` uses keyset pagination on `rowid`.

---

## 4. The real driver

`firecracker_driver.py` boots one VM in these timed phases:

| phase            | what happens                                                                                              |
| ---------------- | --------------------------------------------------------------------------------------------------------- |
| `copy_disk`      | copy the base image to `<workdir>/<id>.ext4`                                                              |
| `spawn`          | start `firecracker --api-sock <workdir>/<id>.sock` in its own session, write `<id>.pid`                   |
| `socket`         | wait for the API socket                                                                                   |
| `configure`      | `PUT /machine-config`, `/boot-source`, `/drives/rootfs`, and `/vsock`, `/network-interfaces/eth0` when on |
| `instance_start` | `PUT /actions`                                                                                            |
| `guest_ready`    | wait for the ready marker on the guest console                                                            |
| `network`        | send the guest its address (4.3), only when the network is on                                             |

**Readiness.** A reader task drains the console for the VM's whole life and searches a rolling 8 KB buffer for the marker, because text arrives in pieces of any size.

**Stop.** SIGTERM, then SIGKILL, then the socket, disk, pid, `.net` and log files are removed. After a crash a new driver finds the old process from the pid file, or by searching `/proc`, and checks that its command line names that VM's socket, so a recycled pid is never killed.

**Exec.** The guest's vsock device is a unix socket on the host. `exec()` connects to `<id>.vsock`, sends `CONNECT 5000`, then one JSON line `{"cmd", "timeout"}`, and reads one JSON line back. In the guest, `agent.py` runs `sh -c <cmd>` in its own process group, cuts each stream at 1 MiB, and serves connections in threads. The exit code is `128 + signal` for a killed command. The agent is PID 1 and prints the ready marker only when it listens. `MAX_CONCURRENT_EXEC` commands run at once over all VMs. `MAX_EXEC_WAITING` more wait, and a full line gets `503`.

**VM ids** become file names and must match `^[A-Za-z0-9_-]{1,64}$`.

**Snapshots.** With `MICROVM_SNAPSHOT_SIZES=1x128` a VM of that size is restored, not booted. Other sizes boot cold.

- _Build._ At startup the driver boots one VM, waits for its agent, pauses it and saves state, memory and disk to `<workdir>/snapshots/<key>/`. The `ready` file is written last. A folder without it is built again. If the build fails, the size boots cold.
- _Key._ A hash of the Firecracker version, kernel and image (path, size, mtime), boot arguments, ready marker, size, and whether the network is on. Old folders stay on disk.
- _Restore._ `copy_disk`, start Firecracker, `PUT /snapshot/load` paused with `vsock_override` (and `network_overrides`), `PATCH /drives/rootfs` to the VM's own disk, resume. Firecracker 1.18 rejects `drive_overrides`. The VM is ready when its agent answers, because a restored VM prints nothing.
- _Limit._ `MICROVM_RESTORE_CONCURRENCY` restores run and the others wait in `queue`. A burst of restores is slower per VM than the same restores in turn (7.4). `boot_ms` includes the wait.
- _Overload._ The service counts boots it has accepted. When that reaches `MICROVM_RESTORE_CONCURRENCY` + `MICROVM_RESTORE_QUEUE`, `POST /vms` for a size with a snapshot returns `503` before it stores the request, so the key stays free. A count inside the driver does not work: it moves only when a boot task reaches the queue, and 100 requests that arrive together are all accepted first. A load test found this: the queue grew to 97 and the last VMs timed out at `BOOT_TIMEOUT`.

### 4.1 Shell

A shell is a second mode of the vsock port. The host sends `{"shell": {"cols": 80, "rows": 24}}` and waits for `{"shell": "ok"}`. After that both sides send frames: one type byte, a 4-byte big-endian length, the payload. The host sends `DATA` and `RESIZE`. The agent sends `DATA` and `EXIT`. The agent opens a pseudo-terminal and starts `sh -l` as session leader with that terminal, so Ctrl-C reaches the foreground job and `vim` and `top` work. When the host closes the connection, the agent sends `SIGHUP` and kills every process of the session, background jobs included.

`shell.py` is the WebSocket side. It closes the shell when the browser leaves, the shell exits, the VM ends the connection, or nothing moves for `SHELL_IDLE_SECONDS`. It refuses an unknown or non-`running` VM, a fifth shell on one VM, and a page from another origin (browsers do not apply the same-origin rule to WebSockets). A shell is not a state, so it writes no event. Billing is not affected. Rebuild the image with `guest/build.sh` after any change to `guest/agent.py`.

### 4.2 Configuration

Read from the environment of the shell that starts uvicorn.

| env var                                                                                                     | default                                                      | meaning                                                               |
| ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------ | --------------------------------------------------------------------- |
| `MICROVM_DRIVER`                                                                                            | fake                                                         | `firecracker` for real VMs                                            |
| `FIRECRACKER_BIN`                                                                                           | `firecracker`                                                | full path of the binary                                               |
| `MICROVM_KERNEL`, `MICROVM_ROOTFS`                                                                          | required                                                     | the `vmlinux` file and the base disk                                  |
| `MICROVM_WORKDIR`                                                                                           | `/tmp/microvm`                                               | per-VM files. Use a real disk, not a RAM disk                         |
| `MICROVM_BOOT_ARGS`                                                                                         | `keep_bootcon console=ttyS0 reboot=k panic=1`                | kernel arguments                                                      |
| `MICROVM_READY_MARKER`                                                                                      | `microvm-ready` with vsock, else `login:`                    | console text that means the guest is up                               |
| `MICROVM_READY_TIMEOUT`, `BOOT_TIMEOUT`                                                                     | `10`, `5`                                                    | seconds. `BOOT_TIMEOUT` must be higher and includes the restore queue |
| `MICROVM_WAIT_FOR`                                                                                          | `console`                                                    | `started` returns once `InstanceStart` is accepted                    |
| `MICROVM_DISK`                                                                                              | `copy`                                                       | `cp` makes sparse copies. Use it with snapshots                       |
| `MICROVM_KEEP_LOGS`                                                                                         | `0`                                                          | `1` keeps each VM's console in `<workdir>/<id>.log`                   |
| `MICROVM_VSOCK`                                                                                             | `0`                                                          | `1` adds the vsock device. Needed for `exec`, shells and the network  |
| `MICROVM_SNAPSHOT_SIZES`                                                                                    | empty                                                        | sizes to restore, as `<vcpus>x<mem_mib>`, for example `1x128`         |
| `MICROVM_RESTORE_CONCURRENCY`, `MICROVM_RESTORE_QUEUE`                                                      | `3`, `32`                                                    | restores that run, restores that may wait                             |
| `MAX_LIVE`                                                                                                  | `100`                                                        | VMs at once                                                           |
| `MAX_CONCURRENT_EXEC`, `MAX_EXEC_WAITING`                                                                   | `6`, `256`                                                   | commands that run, commands that may wait                             |
| `SHELL_MAX_PER_VM`, `SHELL_IDLE_SECONDS`                                                                    | `4`, `900`                                                   | shells per VM, idle limit                                             |
| `MICROVM_NET`                                                                                               | `0`                                                          | `1` gives every VM a network interface (4.3)                          |
| `MICROVM_NET_BRIDGE`, `MICROVM_NET_TAP_PREFIX`, `MICROVM_NET_POOL`, `MICROVM_NET_SUBNET`, `MICROVM_NET_DNS` | `mvmbr0`, `mvmtap`, `128`, `10.20.0.0/24`, `1.1.1.1 8.8.8.8` | `net/setup.sh` reads the same variables                               |
| `RECONCILE_INTERVAL`                                                                                        | `5`                                                          | seconds between passes. `0` turns it off                              |
| `MICROVM_DB`                                                                                                | `microvm.db`                                                 | sqlite file                                                           |
| `FAKE_LATENCY`, `FAKE_FAIL_RATE`                                                                            | `0.05`, `0`                                                  | fake driver boot time and failure fraction                            |

Values used for the measurements: ready timeout `30`, `BOOT_TIMEOUT` `40`, `MICROVM_DISK=cp`, `MICROVM_BOOT_ARGS="console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"`.

### 4.3 Network

With `MICROVM_NET=1` every VM has one interface, `eth0`, on a shared bridge. VMs reach each other, ping the host's gateway address and reach the internet.

```
VM eth0 -- tap (mvmtapN) -- bridge mvmbr0 (10.20.0.1) -- host -- NAT -- internet
```

- **Pool.** `sudo net/setup.sh` makes the bridge, `MICROVM_NET_POOL` taps owned by the user who ran `sudo`, forwarding and the firewall. It is safe to repeat. The service takes a tap per VM and gives it back at `stop`, so it needs no root. Taps, bridge and rules vanish at reboot: `deploy/microvm-net.service` re-runs the script. `net/teardown.sh` removes everything.
- **Address.** The tap index decides the tap name, the address (`10.20.0.10` + index) and the MAC. A reused tap keeps its address, so no stale ARP entry exists. The driver writes the index to `<workdir>/<id>.net`. A new service reads these files back, and the reconciler treats a leftover one as a stray.
- **Guest setup.** After the guest is ready, the driver sends one shell script through the agent. It sets MAC, address, route, `/etc/resolv.conf` and the host name (the VM id). The agent does not change. The image needs `ip` (Alpine has it).
- **Snapshots.** The snapshot is taken from a VM with an unconfigured `eth0`. Each clone gets its own tap through `network_overrides` and then the same script.

| traffic (`nft` table `inet microvm`)                                                                    | result                                                |
| ------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| VM to VM                                                                                                | allowed                                               |
| VM to the host: ping of the gateway                                                                     | allowed                                               |
| VM to the host: anything else                                                                           | dropped. A guest cannot reach the service's port 8000 |
| VM to private ranges (`10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`, `127/8`, multicast) | dropped. A guest cannot reach the LAN                 |
| VM to the internet                                                                                      | allowed, with NAT                                     |
| a packet not from the VM subnet, any IPv6                                                               | dropped                                               |
| a new connection from outside to a VM                                                                   | dropped                                               |

If `ufw` is on, allow the bridge: `sudo ufw route allow in on mvmbr0`. The image has no SSH server. Use `exec` or the terminal. A machine on the LAN cannot reach a VM, only the host can.

---

## 5. Setup

**Host.** Firecracker needs `/dev/kvm` and a user in the `kvm` group (`sudo usermod -aG kvm $USER`, log in again).

- _x86_64 Linux_ (native KVM): `setup_x86_linux.md` has every step. `systemd-detect-virt` must print `none`.
- _Apple Silicon:_ a UTM VM with Apple Virtualization (Ubuntu Server 24.04 arm64), M3 or newer, macOS 15 or newer. `dmesg | grep -iE 'EL2|EL1'` must show `All CPU(s) started at EL2` and `Hyp nVHE mode initialized`. With `EL1` and `HYP mode not available`, nested virtualization is off.

**Files.** Firecracker's CI publishes a kernel and an Ubuntu image for each architecture (`.../firecracker-ci/20261209-90f750c9a2cf-0/<arch>/`, `vmlinux-6.1.188`). The kernel needs `CONFIG_VIRTIO_VSOCKETS`, `VSOCKETS`, `UNIX98_PTYS`, `DEVPTS_FS`, `EXT4_FS`, `VIRTIO_BLK` and, for the network, `VIRTIO_NET`, all `=y`. The Ubuntu image takes 6 to 10 s to boot (7.1), so the service uses the agent image.

**Agent image.** `sudo guest/build.sh ~/agent.ext4` downloads a pinned Alpine root filesystem for `uname -m` (checksum verified), installs `python3` in a chroot, adds `guest/agent.py` and `guest/init.sh`, and writes a 128 MB ext4 file. It needs root and network. `quiet loglevel=0` in the boot arguments matters: kernel messages on the serial console cost a third of the Ubuntu boot time.

**Run.**

```bash
uv sync
source env.sh          # or ~/env.microvm.sh: MICROVM_DRIVER, FIRECRACKER_BIN, MICROVM_KERNEL, MICROVM_ROOTFS, ...
uv run uvicorn main:app --port 8000
curl -X POST localhost:8000/vms -H 'Idempotency-Key: demo-1' -H 'content-type: application/json' -d '{"vcpus":1,"mem_mib":128}'
```

If `boot_ms` is about 50 and there is no `boot phases` note, the fake driver is running: `MICROVM_DRIVER` was not exported in that shell. For the network, run `sudo net/setup.sh` once and set `MICROVM_NET=1`.

---

## 6. Testing

```bash
uv run pytest                                # real-VM tests run when /dev/kvm and the settings exist
MILLION_N=20000 uv run pytest -m slow -s     # rehearsal; without MILLION_N one million VM lifecycles
RUN_CHAOS=1 LOAD_VMS=100 uv run pytest -m slow tests/test_load.py -s --basetemp=$HOME/pt
```

On the Dell (KVM, agent image, network on) `uv run pytest` gives 264 passed and 12 skipped in 80 s. Without KVM about 230 tests run in 25 s and the real-VM ones skip. **CI** (`.github/workflows/ci.yml`) runs `uv run pytest` on every push to `main` and pull request, on x64 and arm runners. They have no KVM, so only the tests without VMs run.

| file                                                           | covers                                                                                                                                                                                                                                                   |
| -------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_service.py`                                              | create, get, list, validation, duplicate storms, a duplicate mid-boot, key reuse, failure replay, restart                                                                                                                                                |
| `test_failures.py`, `test_lifecycle.py`                        | hung and failed boots, failed cleanup, late boots, no leaks, delete (idempotent, concurrent, mid-boot), capacity races, shutdown, recovery                                                                                                               |
| `test_billing.py`                                              | one charge per VM that ran, fifty concurrent deletes, a failed boot free, charge and state rolling back together, the database refusing a second row                                                                                                     |
| `test_events.py`                                               | an event and a kind for every change of state, paging, percentiles, dashboard against `/stats`, `/metrics` line by line, no external address or HTML injection in the page                                                                               |
| `test_firecracker.py`                                          | the real driver against the fake binary: a failure at each request, early exit, silent guest, cancelled boot, orphans, recycled pid                                                                                                                      |
| `test_exec.py`                                                 | the endpoint's rules, then real VMs: output, exit codes, timeout kills the process group, 1 MiB cap, parallel commands, separate disks, files removed on stop, the exec gate, the hint for an image without the agent                                    |
| `test_shell_agent.py`, `test_shell_bridge.py`, `test_shell.py` | the agent's shell with a real pty, the WebSocket bridge, and the whole path through uvicorn and a real VM                                                                                                                                                |
| `test_ui.py`, `ui_check.js`                                    | the management page: no external address, no HTML injection, the script runs against a fake terminal (needs `node`)                                                                                                                                      |
| `test_admission.py`                                            | the exec line (at most N run, a full line is refused, a slot is freed after an error), and the limit on starting VMs (a burst of 40 lets exactly 10 in)                                                                                                  |
| `test_restore.py`                                              | restore against real VMs: speed, isolation, parallel restores, cleanup, one build                                                                                                                                                                        |
| `test_network.py`                                              | no root and no VM: addresses, the tap pool, the guest script, the order of the firewall rules and `nft -c`, tap bookkeeping, the busy-tap check                                                                                                          |
| `test_network_vms.py`                                          | real VMs: own address and name, VM to VM, a guest cannot reach the host or the LAN, internet and DNS, tap reuse, restored clones, an empty pool. A busy tap fails the run at the start. `MICROVM_LAN_PROBE=<lan host>:<port>` checks a real LAN listener |
| `test_chaos.py`, `test_monkey.py`                              | faults against real VMs (`RUN_CHAOS=1`): `kill -9` of the service mid-boot, Firecracker killed, a full disk, a seeded random mix of creates, deletes, execs and kills. Each checks the host for leaks                                                    |
| `test_load.py`, `test_load_helpers.py`, `test_million.py`      | the load test, its checks without VMs, and one million create-delete cycles                                                                                                                                                                              |

The tests were checked by breaking the code on purpose: removing cleanup, the timeout, the compare-and-set, the capacity check, the admission check or the process kill each made tests fail.

### 6.1 Load test

`tests/test_load.py` starts the real service with snapshots and puts `LOAD_VMS` (default 100) VMs through these phases:

| phase                  | what happens                                                         | what it proves                                                      |
| ---------------------- | -------------------------------------------------------------------- | ------------------------------------------------------------------- |
| ramp                   | N clients create N VMs at once                                       | the 503 line works: clients retry with the same key and all N start |
| liveness, probe, flush | every VM runs a command, one at a time then all at once, then `sync` | each VM answers on its own disk. The probe and flush only measure   |
| duplicates             | 30 keys sent again, then one key with another body                   | the same VM comes back, `409` for the other body                    |
| kills                  | 10% of the Firecracker processes get `kill -9`                       | the reconciler fails them as `process_died`                         |
| churn                  | 20% deleted by three callers each while as many are created          | deletes are idempotent, slots are reused                            |
| crash                  | the service gets `kill -9` in a wave of creates, then restarts       | no process or file is left, every VM that ran is charged            |
| again                  | N VMs after the restart, then `SIGTERM`                              | recovery works and shutdown stops every VM                          |
| audit                  | the database is read again without the service                       | see below                                                           |

Two checks do not take the service's word. The clients keep their own record of every VM they saw `running`, and each needs a charge. The audit reads the database with its own rules: no unfinished VM, events equal to history, every failure has a kind and a note, a charge for each VM that ran and none for the others, the right amounts, no file left in the work folder. A failed assertion prints the first failures with kind and note. The report goes to `logs/load/load_<N>_<time>.json`.

The test skips when free memory or disk is below its guess. `LOAD_FORCE=1` runs it anyway. A restart ends every running VM (`orphaned_by_restart`), so the crash phase checks that recovery is clean, not that VMs survive.

---

## 7. Performance

Two hosts. **Mac:** UTM Ubuntu 24.04 arm64 on an M3 Pro, nested virtualization, 6 CPUs and 4.4 GB at first, later 10 CPUs and 12 GB. **Dell:** x86_64, Kubuntu 24.04, native KVM, 24 CPUs, about 120 GB of free memory. Same code, same image recipe, same settings.

### 7.1 Boot and restore on the Mac

Median in ms. Launch = spawn + socket + configure + start.

| run                                   | copy_disk | launch | guest_ready | total          |
| ------------------------------------- | --------- | ------ | ----------- | -------------- |
| Ubuntu image, default boot args       | 722       | 29     | 9,506       | 10,309         |
| Ubuntu image + `quiet loglevel=0`     | 625       | 25     | 6,347       | 6,929          |
| minimal 64 MB image                   | 113       | 47     | 919         | 1,076          |
| agent image (Alpine, python)          |           |        |             | 1,600 to 1,850 |
| agent image, restored from a snapshot | 36        | 3 + 5  | 305         | 352            |

The kernel takes about 605 ms of a 1 s boot (72%), `/init` 30 ms, the rest is outside the guest clock. Eight experiments (a smaller image, no journal, `mitigations=off`, `random.trust_cpu=on`, 128 MiB) gave no measurable gain: the same control image varied by 167 ms between runs, more than any experiment. Each is a file in `benchmarks/` with its log in `logs/benchmarks/`. A normal boot cannot get under 500 ms here, so restore exists. Ten restores were all under 500 ms (slowest 387 ms). The first command after a restore takes about 300 ms (89% of the total) and the next ones 43 ms, against 3.4 ms in a VM that booted normally. Page faults of the lazily loaded memory explain part of it. The rest is open.

Control plane only, fake driver, 1,000,000 create-delete cycles with 200 workers on 2 cores: 2,590 cycles/s, create p50 42 ms and p99 72 ms, `GET` p99 0.09 ms at 1M rows, peak memory 109 MB, nothing leaked.

### 7.2 Where the Mac stopped scaling

`benchmarks/ramp_memory.py` starts restored VMs in batches of 5 and records host and per-VM numbers.

- _6 CPUs, 4.4 GB._ Fine up to about 55 VMs. At 55 to 70 the host went to 0% idle, CPU per VM rose from 1 to 2% to 7 to 9%, `guest_ready` grew to 9.8 s, and then the agent timed out. Memory did not explain it (4 MiB of Pss per VM, 2.4 GB free at 60 VMs). Disk did not either (iowait 0 to 3%, the slow phase was `guest_ready`, not `copy_disk`). I think nested virtualization is the cause. It is not proven.
- _10 CPUs, 12 GB._ 100 VMs started cleanly: batches of 1.4 to 2.1 s, host 89% idle, 7.8 GB free.
- _100-VM load test on the Mac._ Failed: 59 to 61 of 100 VMs running, the rest `boot_timeout`. The cause was the admission race in 4 (about 97 VMs queued), not the CPU. It has not been repeated on the Mac with the fix.
- _A burst of restores_ (6 CPUs): 1 clone 358 ms, 4 clones 1,325 ms, 8 clones 2,834 ms, 16 clones 8,329 ms. About 3 clones per second up to 8, then lower. A private copy of the memory file changed nothing, and the disk was ruled out (`wa` at 0). This is why restores have a limit and a queue.

### 7.3 Dell results

`RUN_CHAOS=1 LOAD_VMS=100`, snapshots, network on, run twice (`logs/load/load_100_20261222_210245.json`, `..._221750.json`). Both passed with a clean audit and no process left (`pgrep firecracker` printed 0).

|                                             | run 1                                        | run 2             |
| ------------------------------------------- | -------------------------------------------- | ----------------- |
| 100 VMs started in                          | 1.8 s (55 per s)                             | 1.8 s (56 per s)  |
| requests refused as `overloaded` (retried)  | 65                                           | 65                |
| client latency p50, p99                     | 0.88, 1.71 s                                 | 0.87, 1.73 s      |
| `boot_ms` p50, p99                          | 256, 585                                     | 210, 592          |
| phases p50: queue, copy_disk, spawn, socket | 202, 16, 0.6, 4.8                            | 159, 16, 0.6, 4.6 |
| phases p50: restore, guest_ready, network   | 5.8, 8.2, 16.6                               | 5.8, 8.1, 16.6    |
| command in each of 100 VMs p50, max         | 2, 20 ms                                     | 2, 12 ms          |
| `sync` in all 100 VMs at once, max          | 12 ms                                        | 8 ms              |
| restart, shutdown                           | 3.9 s, 0.5 s                                 | 3.8 s, 0.5 s      |
| failures by kind                            | 110 `orphaned_by_restart`, 10 `process_died` | same              |
| charged VMs                                 | 140                                          | 140               |

The failures are the test's own faults: the restart and the 10 kills. `benchmarks/ramp_memory.py` to 100 VMs on the Dell: batches of 5 in 0.1 s, the host 99% idle, one VM at most 1% of a core, 4 MiB of Pss per VM, 120 GB free. The slowest phase is the queue (150 to 200 ms), because only 3 restores run at once. With 24 cores `MICROVM_RESTORE_CONCURRENCY` can go higher. That is not measured yet.

### 7.4 Mac and Dell side by side

|                                                 | Mac (nested, 10 CPUs, 12 GB)    | Dell (native, 24 CPUs)   |
| ----------------------------------------------- | ------------------------------- | ------------------------ |
| `snapshot/load`                                 | 5.4 ms                          | 5.8 ms                   |
| copy of the disk                                | 36 ms                           | 16 ms                    |
| restored VM ready (first answer from the agent) | 305 ms                          | 8 ms                     |
| a command in a restored VM                      | 43 ms                           | 1 to 2 ms                |
| 100 VMs in batches of 5 (`ramp_memory.py`)      | 1.4 to 2.1 s per batch          | 0.1 s per batch          |
| host CPU during the ramp                        | 89% idle                        | 99% idle                 |
| 100-VM load test                                | failed before the admission fix | passed, 100 VMs in 1.8 s |
| memory per restored VM (Pss)                    | 4 MiB                           | 4 MiB                    |

The restore call itself costs the same on both. Everything after the guest resumes is 30 to 40 times faster on the Dell, and the burst limit of the Mac (about 3 restores per second) does not appear. The Mac figures for one VM are measured one at a time, the Dell figures under a burst of 100 with the network on, so the table favours the Mac if anything. The gap cannot be assigned to one cause. Native against nested KVM, arm64 against x86_64, 10 against 24 CPUs and 12 against 120 GB all changed at once. To remove the CPU count, run `ramp_memory.py` on the Dell under `taskset -c 0-5`. Cold boots on the Dell have not been measured.

---

## 8. Moving from arm64 to x86

The service, the agent (Python), the API and the tests are the same on both. Only the files that depend on the machine differ.

| item                | arm64 (Mac, UTM)                                  | x86_64 (Dell)                                                                                                 |
| ------------------- | ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| KVM                 | nested: KVM inside a UTM VM (EL2)                 | native VT-x on bare metal (`systemd-detect-virt` prints `none`). A WSL2 or VM host would be nested again      |
| Firecracker, kernel | `...-aarch64` release, kernel from `.../aarch64/` | `...-x86_64`, kernel from `.../x86_64/`. Same version `6.1.188`                                               |
| agent image         | `guest/build.sh` builds Alpine for `uname -m`     | the same script builds x86 Alpine. An image or a snapshot from one architecture does not boot on the other    |
| guest reset         | the console shows `KVM_SYSTEM_EVENT`              | no such line: the guest resets through the keyboard controller (`reboot=k`) and Firecracker exits with code 0 |
| CI runner           | `ubuntu-24.04-arm`                                | `ubuntu-24.04`                                                                                                |

One thing broke on the move. The hint "check that MICROVM_ROOTFS is the agent image" appeared only when the console showed `KVM_SYSTEM_EVENT`, which exists on arm64 only. On x86 `test_image_without_agent_fails_with_a_hint` failed. The hint now also appears when Firecracker exits with code 0 before the guest is ready. The other 261 tests passed unchanged. The kernel check for `VIRTIO_NET` and the steps of a new host are in `setup_x86_linux.md`.

A snapshot depends on the Firecracker version, the kernel and the image, and the key (4) includes all three. A new host builds its own and never uses a copied one.

---

## 9. Troubleshooting

Every failure shows in the `POST` response (`error`) and in the VM's history.

| error or symptom                                                            | cause                                                                                 |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `cannot start : Permission denied`                                          | `FIRECRACKER_BIN` is empty or wrong in that shell                                     |
| `copying the disk failed: No such file`                                     | a placeholder path in `MICROVM_ROOTFS`                                                |
| `Disk quota exceeded`                                                       | `MICROVM_WORKDIR` is on a RAM disk. Run tests with `--basetemp=$HOME/pt`              |
| `guest never printed '...' within Ns`                                       | the boot is slower than `MICROVM_READY_TIMEOUT`, or the marker does not match `/init` |
| `firecracker exited with code 0 during boot ... the guest restarted itself` | the image has no `/init` or agent. Check `MICROVM_ROOTFS`                             |
| `kernel file cannot be opened`                                              | wrong kernel path                                                                     |
| `Error creating KVM object: Permission denied`                              | the user cannot open `/dev/kvm`                                                       |
| `the bridge mvmbr0 does not exist`                                          | run `sudo net/setup.sh`. It must run again after a reboot                             |
| `Open tap device failed ... Resource busy`                                  | a leftover Firecracker holds that tap. `pgrep -af firecracker`                        |
| a VM has no internet and its route is right                                 | `ufw` drops forwarded traffic, or `net.ipv4.ip_forward` is 0                          |
| `boot_timeout` on many VMs at once                                          | too many VMs starting. Check `refused_overloaded` in `/metrics` and the restore queue |
| the same failure again after fixing the cause                               | a failed key replays its failure. Use a new key                                       |
| `boot_ms` about 50, no `boot phases` note                                   | the fake driver is running                                                            |

Purge everything: stop the service, kill leftover `firecracker` processes, delete `microvm.db*` and the contents of `MICROVM_WORKDIR`.

---

## 10. Limits

- the agent runs commands as root in the guest with no per-command memory or process limit. The VM is the boundary. Orphaned processes in a guest are not reaped
- no file transfer between the host and a VM, and no SSH server in the image
- one service process: `BOOTS` and `STOPS` are in memory. A duplicate that arrives mid-boot on another worker would not wait for the first. Every worker would run the reconciler (safe, but wasteful)
- a restart ends every running VM. The service does not take over the processes of the one that died
- `MAX_LIVE` is a count. It does not look at free memory or disk. With full disk copies 100 VMs need about 12.8 GB. Use `MICROVM_DISK=cp`, or a copy-on-write disk (not built)
- restore covers only the sizes in `MICROVM_SNAPSHOT_SIZES`. Other sizes boot cold in 1 to 2 s. A crash during a snapshot build can leave its Firecracker running, and the reconciler does not look in `snapshots`
- `MAX_CONCURRENT_EXEC=6` is a guess. On the nested Mac, 30 commands at once gave p50 1.4 s against 40 ms alone. It is not tuned for the Dell
- the network is one flat bridge. A VM can use another VM's address, and every VM can reach every other. It is IPv4 only, with no bandwidth limit per VM. The pool size limits the VMs with a network. It suits one user with one cluster
- `DELETE` on a `failed` VM does not retry its cleanup. The reconciler does, at its next pass. A pass scans `/proc` once
- the `events` table only grows. A long-running service needs a retention job. The dashboard reads the last 1000 boots, so it stays fast
- the dashboard and `/ui` have no login. Keep them on a private network
- charges are written but nothing bills them. The prices are placeholders
- the capacity check is a `COUNT(*)` over the VMs that hold a slot: about 25 µs at 100 and 2.7 ms at 100,000

## License

MIT License. See `LICENSE`. Copyright 2026 Harshith Ashok.
