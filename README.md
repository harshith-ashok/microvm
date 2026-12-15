# Setting Up firecracker VM

---

## 1. Setting up the VM

> [!NOTE] use **Apple Virtualization** on top of _UTM_ for second-layer virtualization to work.

```bash
sudo dmesg | grep -iE 'kvm|EL2|EL1'
ls -l /dev/kvm
```

This checks for: 1. Existing support for `/dev/kvm` 2. kvm support for something like `kvm [1]: Hyp mode initialized successfully`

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

`ARCH=“$(uname -m)”` -> to download relevant binary based on system architecture

### 2.1 Install the Ubuntu, VMlinux images from aws

```bash
BASE=https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261209-90f750c9a2cf-0/aarch64
curl -fLO $BASE/vmlinux-6.1.188
curl -fLO $BASE/ubuntu-24.04.squashfs
```

`sqashfs` is set to read-only be default so it needs to be converted to `ext4`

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

> [!IMPORTANT] Ensure you remove the socker before continuing with this
> `sudo rm -f /tmp/firecracker.socket`

---

## 3. Examples requests

_to be run while socket is open_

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

### 3.3 PUT /drives/rootfs

_attach virtual dick to the host_

```bash
sudo curl -X PUT --unix-socket /tmp/firecracker.socket \
  --data "{\"drive_id\": \"rootfs\", \"path_on_host\": \"$ROOTFS\", \"is_root_device\": true, \"is_read_only\": false}" \
  http://localhost/drives/rootfs
```

### 3.4 PUT /actions

_Main command to start boot sequence_

```bash
sudo curl -X PUT --unix-socket /tmp/firecracker.socket \
  --data '{"action_type": "InstanceStart"}' http://localhost/actions
```

---

## 4. Verify MicroVM

_check boot time_

```log
root@ubuntu-fc-uvm:~# systemd-analyze
Startup finished in 2.096s (kernel) + 8.433s (userspace) = 10.529s
graphical.target reached after 8.314s in userspace.
```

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
```

