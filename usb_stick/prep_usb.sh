#!/bin/bash
# Usage: sudo ./prep_usb.sh /dev/sdX LABEL
# Example: sudo ./prep_usb.sh /dev/sdb rachel

set -e  # exit if anything fails

DEVICE=$1
LABEL=$2
USER_NAME="2cp"
MOUNT_DIR="/media/$USER_NAME/$LABEL"

if [ -z "$DEVICE" ] || [ -z "$LABEL" ]; then
  echo "Usage: sudo $0 /dev/sdX LABEL"
  exit 1
fi

echo ">>> Preparing $DEVICE with label '$LABEL'..."

# Wipe existing filesystem signatures
wipefs -a "$DEVICE"

# Create ext4 filesystem with label
mkfs.ext4 -F -L "$LABEL" "$DEVICE"

# Create mount directory
mkdir -p "$MOUNT_DIR"
chown "$USER_NAME":"$USER_NAME" "$MOUNT_DIR"

echo ">>> Done! When plugged in, the USB should mount at: $MOUNT_DIR"