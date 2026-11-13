#!/bin/bash
# Usage: sudo ./prep_usb_partition.sh /dev/sdX LABEL
# Example: sudo ./prep_usb_partition.sh /dev/sda rachel
# Example: sudo ./prep_usb_partition.sh /dev/sda elancell

set -e

DEVICE=$1
LABEL=$2
USER_NAME="2cp"
MOUNT_DIR="/media/$USER_NAME/$LABEL"

if [ -z "$DEVICE" ] || [ -z "$LABEL" ]; then
  echo "Usage: sudo $0 /dev/sdX LABEL"
  exit 1
fi

# Safety check – don’t allow system disks
if [[ "$DEVICE" == "/dev/mmcblk0" || "$DEVICE" == "/dev/sda" && "$(lsblk -no MOUNTPOINT $DEVICE)" == "/" ]]; then
  echo "ERROR: $DEVICE looks like the system disk. Aborting!"
  exit 1
fi

echo ">>> Preparing $DEVICE with partition and label '$LABEL'..."

# Unmount any mounted partitions
for mp in $(lsblk -ln -o MOUNTPOINT "$DEVICE" | grep -v "^$"); do
    echo ">>> Unmounting $mp ..."
    sudo umount "$mp" || true
done

# Wipe existing filesystem signatures
wipefs -a "$DEVICE"

# Create a single primary partition spanning entire disk
parted -s "$DEVICE" mklabel gpt
parted -s -a optimal "$DEVICE" mkpart primary ext4 0% 100%

# Give the kernel time to recognize the new partition
sleep 1

# Get the partition name (e.g., /dev/sda1)
PARTITION=$(lsblk -ln -o NAME "$DEVICE" | tail -n1)
PARTITION="/dev/$PARTITION"

# Format the partition as ext4 with the label
echo ">>> Formatting $PARTITION as ext4 with label '$LABEL'..."
mkfs.ext4 -F -L "$LABEL" "$PARTITION"

# Flush writes and wait a moment to ensure kernel sees the label
sync
sleep 1

# Create mount directory
mkdir -p "$MOUNT_DIR"
chown "$USER_NAME":"$USER_NAME" "$MOUNT_DIR"

# Power off USB stick safely
udisksctl power-off -b "$DEVICE" || echo "Warning: could not power off $DEVICE automatically"

echo ">>> Done! USB stick '$LABEL' is ready and safe to remove."
echo ">>> When plugged into Raspberry Pi, it should auto-mount at /media/$USER_NAME/$LABEL"
