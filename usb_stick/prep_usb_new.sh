#!/bin/bash
# Usage: sudo ./prep_usb.sh /dev/sdX LABEL
# Example: sudo ./prep_usb.sh /dev/sda rachel

set -e  # exit if anything fails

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

echo ">>> Preparing $DEVICE with label '$LABEL'..."

# Unmount any mounted partitions of this device
echo ">>> Unmounting any mounted partitions on $DEVICE..."
for part in $(lsblk -ln -o NAME "$DEVICE" | tail -n +2); do
  if mount | grep -q "/dev/$part"; then
    umount "/dev/$part" || true
  fi
done

# Wipe existing filesystem signatures
wipefs -a "$DEVICE"

# Create ext4 filesystem with label
mkfs.ext4 -F -L "$LABEL" "$DEVICE"

# Create mount directory
mkdir -p "$MOUNT_DIR"
chown "$USER_NAME":"$USER_NAME" "$MOUNT_DIR"

# Flush writes
sync

# Power off USB stick (safe eject)
echo ">>> Flushing buffers and powering off $DEVICE..."
udisksctl power-off -b "$DEVICE" || echo "Warning: could not power off $DEVICE automatically"

echo ">>> Done! USB stick '$LABEL' is ready and safe to remove."
