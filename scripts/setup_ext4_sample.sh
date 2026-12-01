#!/usr/bin/env bash
# Create a small ext4 image and loop-mount it under usb-sample/ext4 so the
# USB write feature can be trialed against a real ext4 filesystem without a
# physical stick. The mount step needs root (sudo); image creation does not.
#
# Usage:
#   bash scripts/setup_ext4_sample.sh setup     # create + mount
#   bash scripts/setup_ext4_sample.sh teardown  # unmount (image kept)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SAMPLE_DIR="$ROOT/usb-sample"
MNT="$SAMPLE_DIR/ext4"
IMG="$SAMPLE_DIR/usb-sample.ext4.img"
SIZE_MB="${USB_SAMPLE_SIZE_MB:-128}"
ACTION="${1:-setup}"

SUDO=""
if [[ $EUID -ne 0 ]]; then
  SUDO="sudo"
fi

case "$ACTION" in
  setup)
    mkdir -p "$MNT"
    if [[ ! -f "$IMG" ]]; then
      echo "[1/3] creating ${SIZE_MB} MiB ext4 image: $IMG"
      truncate -s "${SIZE_MB}M" "$IMG"
      mkfs.ext4 -q -F -L offline-deb-usb "$IMG"
    else
      echo "[1/3] image already exists: $IMG"
    fi

    if mountpoint -q "$MNT"; then
      echo "[2/3] $MNT is already a mount point"
    else
      echo "[2/3] loop-mounting image at $MNT (may prompt for sudo)"
      $SUDO mount -o loop "$IMG" "$MNT"
      $SUDO chown "$(id -u):$(id -g)" "$MNT"
    fi
    echo "[3/3] done. Trial write target (local run):"
    echo "      DEB_USB_ROOT=$MNT .venv/bin/python -I -m uvicorn app.main:app --port 8000"
    echo "      For Docker Compose, change the USB volume to ./usb-sample/ext4:/usb"
    ;;
  teardown)
    if mountpoint -q "$MNT"; then
      echo "unmounting $MNT"
      $SUDO umount "$MNT"
    else
      echo "$MNT is not mounted"
    fi
    echo "image kept at $IMG; delete it to fully reset the sample"
    ;;
  *)
    echo "usage: $0 [setup|teardown]" >&2
    exit 2
    ;;
esac
