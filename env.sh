export MICROVM_DRIVER=firecracker
export FIRECRACKER_BIN=/home/harshith/firecracker
export MICROVM_KERNEL=/home/harshith/vmlinux-6.1.188
export MICROVM_ROOTFS=/home/harshith/ubuntu-24.04.ext4
export MICROVM_WORKDIR=/home/harshith/microvm-work
export MICROVM_READY_TIMEOUT=30
export BOOT_TIMEOUT=40
export MICROVM_KEEP_LOGS=1
export BASE_ARGS="console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"
export MICROVM_BOOT_ARGS="$BASE_ARGS"
