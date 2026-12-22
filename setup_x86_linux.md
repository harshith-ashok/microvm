# Setup on an x86_64 Linux machine (Kubuntu 24.04)

This machine runs Firecracker on the real CPU. There is no hypervisor under it, so the numbers are the ones to quote for scale.
Run everything in this file on the Dell, in a terminal. Commands that need root use `sudo`.

What differs from the Mac setup:

| | Mac (UTM) | Dell (native) |
| --- | --- | --- |
| CPU architecture | `aarch64` | `x86_64` |
| Virtualization | nested (VM in a VM) | none: `/dev/kvm` is the real CPU |
| Firecracker, kernel, agent image | `aarch64` builds | `x86_64` builds |
| Python code, tests, load test | same | same |

Snapshots do not move between architectures. The service builds new ones on its first start.

## 1. Check the machine

```bash
systemd-detect-virt          # must print: none
lscpu | grep -iE 'model name|^cpu\(s\)|virtualization'
free -m
df -h ~
```

- `systemd-detect-virt` must say `none`. Any other answer means this is a virtual machine, and the setup is nested again.
- `lscpu` must show `VT-x` (Intel) or `AMD-V`. If it shows neither, turn on **Virtualization Technology** in the Dell BIOS (F2 at power-on, section Virtualization Support), then boot again.
- Keep at least 40 GB free in your home folder. 100 VMs with a copied disk each need about 13 GB. Snapshots and test folders need more.
- Keep the repository and the work folder on the Linux ext4 partition. Do not use a Windows (NTFS) partition.

## 2. Packages and uv

```bash
sudo apt update
sudo apt install -y git curl jq squashfs-tools e2fsprogs cpu-checker nftables iproute2
kvm-ok                                    # must say: KVM acceleration can be used
curl -LsSf https://astral.sh/uv/install.sh | sh
exec $SHELL -l                            # makes `uv` available
uv --version
```

Optional: `sudo apt install -y nodejs` lets one UI test run. The test skips itself without it.

## 3. Access to /dev/kvm

```bash
ls -l /dev/kvm
sudo usermod -aG kvm $USER
```

Log out of KDE and log in again, or reboot. Then check:

```bash
id | grep -o kvm                          # must print: kvm
test -r /dev/kvm -a -w /dev/kvm && echo "kvm ok"
```

## 4. Get the code

The repository is private and the Dell only pulls from it. Use a read-only deploy key, as on the Ubuntu VM. A deploy key belongs to one repository on one machine, so make a new key for the Dell.

```bash
ssh-keygen -t ed25519 -N '' -f ~/.ssh/microvm_deploy -C "dell-microvm"
cat ~/.ssh/microvm_deploy.pub
```

On GitHub open the repository, then Settings, Deploy keys, Add deploy key. Paste the public key. Leave **Allow write access** off.

```bash
cat >> ~/.ssh/config <<'EOF'
Host github-microvm
    HostName github.com
    User git
    IdentityFile ~/.ssh/microvm_deploy
    IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config
git clone git@github-microvm:<owner>/<repo>.git ~/microvm
cd ~/microvm
uv sync
```

Replace `<owner>/<repo>` with your repository. Edit code on the Mac only. On the Dell run `git pull`.

## 5. Firecracker

Use the same version as on the Mac, so the two machines differ in one thing only.

```bash
cd ~
V=v1.18.0
ARCH=$(uname -m)                          # x86_64
curl -fL https://github.com/firecracker-microvm/firecracker/releases/download/$V/firecracker-$V-$ARCH.tgz | tar -xz
mv release-$V-$ARCH/firecracker-$V-$ARCH ~/firecracker
rm -rf release-$V-$ARCH
~/firecracker --version                   # must print: Firecracker v1.18.0
```

## 6. The guest kernel

Firecracker's CI publishes the x86_64 kernel at the same version as on the Mac.

```bash
cd ~
BASE=https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261209-90f750c9a2cf-0/x86_64
curl -fLO $BASE/vmlinux-6.1.188
curl -fLO $BASE/vmlinux-6.1.188.config
file vmlinux-6.1.188                      # must say: ELF 64-bit LSB executable, x86-64
```

The guest agent needs vsock and pseudo-terminals, and the VM network needs `virtio_net`, all built into the kernel. Check the config before you go on:

```bash
grep -E '^CONFIG_(VIRTIO_VSOCKETS|VSOCKETS|UNIX98_PTYS|DEVPTS_FS|EXT4_FS|VIRTIO_BLK|VIRTIO_NET)=' vmlinux-6.1.188.config
```

Every one of these seven must show `=y`. `VIRTIO_NET` is for the network of the VMs. If one shows `=m` or is missing, stop and send the output. The kernel would need a rebuild or a different version.

## 7. The agent image

`guest/build.sh` reads the architecture from the machine, so it downloads the x86_64 Alpine automatically.

```bash
cd ~/microvm
sudo ./guest/build.sh                     # writes ~/agent.ext4, about 128 MB
debugfs -R "cat /agent.py" ~/agent.ext4 | grep -c shell_session     # must print 1 or more
```

Do not copy `agent.ext4` from the Mac. It holds aarch64 programs and will not start.

## 8. Settings

The repository's `env.sh` holds the Mac's paths. Make a separate file for the Dell, outside git:

```bash
cat > ~/env.microvm.sh <<'EOF'
export MICROVM_DRIVER=firecracker
export FIRECRACKER_BIN=$HOME/firecracker
export MICROVM_KERNEL=$HOME/vmlinux-6.1.188
export MICROVM_ROOTFS=$HOME/agent.ext4
export MICROVM_WORKDIR=$HOME/microvm-work
export MICROVM_VSOCK=1
export MICROVM_READY_MARKER=microvm-ready
export MICROVM_DISK=cp
export MICROVM_SNAPSHOT_SIZES=1x128
export MICROVM_READY_TIMEOUT=30
export BOOT_TIMEOUT=40
export MICROVM_KEEP_LOGS=1
export MICROVM_BOOT_ARGS="console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"
EOF
mkdir -p ~/microvm-work
```

On the Dell, run `source ~/env.microvm.sh` where this guide used to say `source env.sh`.

The boot arguments are the ones from the Mac. They were not tried on x86. If a VM does not start, see section 11.

## 8b. The VM network

Skip this section if the VMs need no network. With it, the VMs reach each other and the internet. They cannot reach this machine or your LAN. The README (section 4.3) has the rules.

```bash
cd ~/microvm
sudo ./net/setup.sh                       # bridge mvmbr0, 128 taps owned by you, the firewall table "microvm"
ip -br addr show mvmbr0                   # must show 10.20.0.1/24
sudo nft list table inet microvm | head   # the rules
```

Run `sudo ./net/setup.sh` again after every reboot, or let systemd do it (the steps are in `deploy/microvm-net.service`).

If `ufw` is on (`sudo ufw status`), allow the VMs' traffic: `sudo ufw route allow in on mvmbr0`.

Then add this line to `~/env.microvm.sh` and source it again:

```bash
echo 'export MICROVM_NET=1' >> ~/env.microvm.sh
source ~/env.microvm.sh
```

Check it:

```bash
uv run pytest tests/test_network.py -q                  # no VMs: addresses, rules, the guest script
uv run pytest tests/test_network_vms.py -v              # real VMs: ping, the host and LAN are blocked, the internet works
```

A test that needs the internet or your router skips itself when the machine has none.

## 9. Check it in this order

Each step needs the one before it.

**a. The tests without VMs.** They use the fake driver.

```bash
cd ~/microvm
uv run pytest -q
```

Everything must pass. Tests that need a real VM show as skipped.

**b. One real VM.**

```bash
source ~/env.microvm.sh
uv run pytest tests/test_exec.py tests/test_shell.py -v
```

All 26 must pass. These start real Firecracker processes with the agent. This is the first time the x86 kernel and image run, so a failure here is most likely a setting from section 6 to 8.

**c. The service and the page.**

```bash
source ~/env.microvm.sh
uv run uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/ui`. Create one VM. Its `boot_ms` should be about 300 or less from a snapshot (the first start builds the snapshot and is slower). Open its Terminal and run `ls`.

The dashboard and the page have no login. `127.0.0.1` keeps them on this machine. Use `--host 0.0.0.0` only on a network you trust.

**d. How many VMs fit.** This is the number the Mac could not give.

```bash
source ~/env.microvm.sh
uv run python benchmarks/ramp_memory.py --step 5 --max 100 2>&1 | tee ~/ramp_dell.log
pgrep -c firecracker                      # must print 0 afterwards
```

Read it the same way as before: `boot max` jumps and `idle` falls to 0% when the host runs out of CPU. No jump to 100 VMs means this machine holds 100.

**e. The load test.** Only after step d.

```bash
source ~/env.microvm.sh
RUN_CHAOS=1 LOAD_VMS=100 uv run pytest -m slow tests/test_load.py -s --basetemp=$HOME/pt 2>&1 | tee ~/load100_dell.log
```

The test reads the memory and the disk first and skips itself with the numbers if there is not enough. `LOAD_FORCE=1` runs it anyway. Do not use it unless you know the host has room.

## 10. For long runs

- Plug the Dell in. Turn off sleep and screen lock while a test runs: System Settings, Power Management, set **Sleep** to never. A suspend in the middle of a run breaks the timings and the test.
- Use the performance CPU mode: `powerprofilesctl set performance`. Set it back to `balanced` after the run.
- Run long tests in `tmux`, so a closed terminal does not stop them: `sudo apt install -y tmux`, then `tmux new -s run`.
- Raise the open-file limit before you start the service for 100 VMs: `ulimit -n 8192`. The load test does this itself for the service it starts.
- `nproc` counts threads. If hyper-threading is on, the physical core count is half of it. Compare the cliff in step d with the physical cores.
- Make the clock right: `timedatectl` must say `System clock synchronized: yes`. Charges and events use it.

## 11. When something fails

| What you see | What to do |
| --- | --- |
| `/dev/kvm` does not exist | Turn on virtualization in the BIOS (section 1). Check `kvm-ok`. |
| `the bridge mvmbr0 does not exist` when the service starts | Run `sudo ./net/setup.sh`. It must run again after a reboot. |
| A VM has no internet, `ip route` in it is right | `ufw` or another firewall drops the forwarded traffic (section 8b). Check `cat /proc/sys/net/ipv4/ip_forward` prints 1. |
| `Permission denied` on `/dev/kvm` | You are not in the `kvm` group yet. Log out and in again. |
| `Exec format error` when you start `firecracker` | The binary is for the wrong architecture. Check `file ~/firecracker`. It must say x86-64. |
| `firecracker exited with code 0 during boot` | The root image has no `/init` or is for the wrong architecture. Rebuild it with `sudo ./guest/build.sh`. |
| The VM stays `starting`, then `boot timeout` | Read the console log: `ls ~/microvm-work/*/` and the `*.log` file of the VM (`MICROVM_KEEP_LOGS=1` keeps it). If it is empty, the kernel did not start: check `file ~/vmlinux-6.1.188`. If the log stops before `microvm-ready`, the boot arguments may need a change for x86. Send me the log. |
| `cannot start a shell` | The image has an old agent. Rebuild it with `sudo ./guest/build.sh`. |
| A load test skips with a memory or disk message | The message holds the numbers. Free space, or lower `LOAD_VMS`. |
