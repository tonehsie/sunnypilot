#!/usr/bin/env bash
# Called only during AGNOS launch, before any recording process starts.
set -euo pipefail
[ -f /AGNOS ] || exit 0
target=/data/media/0/realdata
cache_dir=/data/sunnypilot-recording
cache=$cache_dir/.op-record.uuid

# Media initialization owns the parents. Never create them as root, or read
# the card identity from an alias or an unrelated mount.
parent=${target%/*}
if [ ! -d "$parent" ] || [ "$(readlink -e -- "$parent")" != "$parent" ] ||
   [ "$(findmnt -rn -T "$parent" -o TARGET)" != /data ]; then
  echo "[recording] unsafe or missing internal media directory: $parent" >&2
  exit 1
fi

prepare_directory() {
  local dir=$1
  [ "$(readlink -m -- "$dir")" = "$dir" ] || return 1
  if [ ! -d "$dir" ]; then
    [ ! -e "$dir" ] && [ ! -L "$dir" ] || return 1
    mkdir -- "$dir" 2>/dev/null || sudo -n mkdir -- "$dir" || return 1
  fi
  [ "$(readlink -e -- "$dir")" = "$dir" ] && [ "$(findmnt -rn -T "$dir" -o TARGET)" = /data ]
}

# Test directory creation and a real write as the logger user, not root.
check_writable() {
  local dir=$1 probe
  if [ ! -r "$dir" ] || [ ! -w "$dir" ] || [ ! -x "$dir" ]; then
    sudo -n chown -h --from=0:0 "$(id -u):$(id -g)" -- "$dir" || return 1
    [ -r "$dir" ] && [ -w "$dir" ] && [ -x "$dir" ] || return 1
  fi
  probe=$(mktemp -d "$dir/.recording-test.XXXXXXXX") || return 1
  local rc=0
  dd if=/dev/zero of="$probe/check" bs=1 count=1 conv=fsync status=none || rc=1
  rm -f -- "$probe/check" && rmdir -- "$probe" || return 1
  return "$rc"
}

prepare_internal() {
  local dir=$1
  prepare_directory "$dir" || return 1
  check_writable "$dir"
}

if [ "${1:-}" = --internal ]; then
  prepare_internal "$target.internal"
  echo "[recording] internal ready: $target.internal"
  exit 0
fi

# No udev by-label links on some AGNOS boots. Remember the UUID locally
# after a successful labelled mount; never guess an sdX device number.
private_cache() {
  [ -d "$cache_dir" ] && [ -O "$cache_dir" ] && [ -G "$cache_dir" ] &&
    [ "$(readlink -e -- "$cache_dir")" = "$cache_dir" ] &&
    [ "$(findmnt -rn -T "$cache_dir" -o TARGET)" = /data ] &&
    [ "$(stat -c '%a' -- "$cache_dir")" = 700 ]
}

read_uuid() {
  local value=""
  [ -f "$1" ] && [ ! -L "$1" ] && [ -r "$1" ] || return 1
  IFS= read -r value < "$1" || [ -n "$value" ] || return 1
  [[ "$value" =~ ^[0-9a-fA-F-]{36}$ ]] || return 1
  uuid=$value
}

uuid=""
persisted=0
if private_cache && read_uuid "$cache"; then
  persisted=1
else
  # A legacy pairing still constrains selection. Migrate it only after
  # the matching card has passed the mount and real write checks.
  read_uuid "$parent/.op-record.uuid" || :
fi

resolve_device() {
  if [ -n "${EXTERNAL_RECORDING_DEVICE:-}" ]; then
    readlink -e -- "$EXTERNAL_RECORDING_DEVICE"
  elif [ -n "$uuid" ] && sudo -n findfs "UUID=$uuid" 2>/dev/null; then
    return 0
  else
    sudo -n findfs LABEL=OP_RECORD 2>/dev/null
  fi
}

select_external() {
  local device info actual source attempt
  for attempt in 1 2 3; do
    if device=$(resolve_device) && [ -b "$device" ]; then break; fi
    [ "$attempt" -lt 3 ] || return 1
    sleep 0.5
  done
  device=$(readlink -e -- "$device") || return 1
  [[ "$device" == /dev/* && "$(readlink -f "/sys/class/block/${device##*/}")" =~ /usb[0-9]+/ ]] || return 1
  info=$(sudo -n blkid -p -o export "$device") || return 1
  grep -qx 'TYPE=ext4' <<< "$info" || return 1
  actual=$(sed -n 's/^UUID=//p' <<< "$info")
  [[ "$actual" =~ ^[0-9a-fA-F-]{36}$ ]] || return 1
  if [ -z "${EXTERNAL_RECORDING_DEVICE:-}" ]; then
    if [ -n "$uuid" ]; then
      [ "$actual" = "$uuid" ] || return 1
    else
      grep -qx 'LABEL=OP_RECORD' <<< "$info" || return 1
    fi
  fi

  if ! mountpoint -q -- "$target"; then
    prepare_directory "$target" || return 1
    if findmnt -rn -S "$device" >/dev/null; then return 1; fi
    sudo -n mount -t ext4 -o rw,nosuid,nodev -- "$device" "$target" || return 1
  fi
  source=$(findmnt -rn -M "$target" -o SOURCE) || return 1
  [ "$(readlink -e -- "$source")" = "$device" ] || return 1
  [ "$(findmnt -rn -M "$target" -o FSTYPE)" = ext4 ] || return 1
  [[ ",$(findmnt -rn -M "$target" -o OPTIONS)," == *,rw,* ]] || return 1
  check_writable "$target" || return 1
  if [ "$persisted" = 0 ] && [ -z "${EXTERNAL_RECORDING_DEVICE:-}" ] && private_cache; then
    local tmp
    if tmp=$(mktemp "$cache.XXXXXX") && printf '%s\n' "$actual" > "$tmp" && mv -fT -- "$tmp" "$cache"; then
      echo "[recording] card UUID saved"
    else
      if [ -n "$tmp" ]; then rm -f -- "$tmp" || :; fi
      echo "[recording] UUID cache write failed; keeping verified mount" >&2
    fi
  fi
  echo "[recording] external ready: $device -> $target"
}

[ "$(readlink -m -- "$target")" = "$target" ] || exit 1
if ! select_external; then
  # Only reuse the primary path if the internal filesystem is still exposed.
  prepare_internal "$target" || exit 1
  echo "[recording] external unavailable; internal ready: $target"
fi
