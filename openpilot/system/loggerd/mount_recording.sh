#!/usr/bin/env bash
# The recording partition is labelled OP_RECORD. Do not guess a USB device by sdX order.
set -eu
[ -f /AGNOS ] || exit 0
for tool in readlink mountpoint findmnt sudo; do
  command -v "$tool" >/dev/null || exit 1
done
target=/data/media/0/realdata
device=${EXTERNAL_RECORDING_DEVICE:-/dev/disk/by-label/OP_RECORD}
if [ ! -b "$device" ] && [ -z "${EXTERNAL_RECORDING_DEVICE:-}" ]; then
  device=$(findfs LABEL=OP_RECORD 2>/dev/null) || exit 1
fi
[ -b "$device" ] || exit 1
[ ! -L "$target" ] || exit 1
device=$(readlink -f -- "$device")
if ! mountpoint -q -- "$target"; then
  if findmnt -rn -S "$device" >/dev/null; then exit 1; fi
  sudo -n mkdir -p -- "$target"
  sudo -n mount -t ext4 -o rw,nosuid,nodev -- "$device" "$target"
fi
source=$(findmnt -rn -M "$target" -o SOURCE)
[ "$(readlink -f -- "$source")" = "$device" ] || exit 1
[ "$(findmnt -rn -M "$target" -o FSTYPE)" = ext4 ] || exit 1
if [ ! -w "$target" ]; then sudo -n chown 1000:1000 -- "$target"; fi
echo "[recording] $device -> $target"
