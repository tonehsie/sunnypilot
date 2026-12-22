"""Verified UTC plus a read-only RTC counter for provisional 3X boot time."""
import hashlib
import os
import stat
import tempfile
from pathlib import Path

from openpilot.common.time_helpers import MAX_DATE, min_date

SAVED = Path("/data/sunnypilot-gnss/last-verified.utc")
PROVISIONAL = Path("/dev/shm/eg25-time.provisional")
RTC = Path("/sys/class/rtc/rtc0/since_epoch")
MAX_RTC_GAP = 7 * 86400


def pending():
  try:
    return PROVISIONAL.exists()
  except OSError:
    return True


def in_range(utc):
  return min_date().timestamp() < utc < MAX_DATE.timestamp()


def read_rtc():
  try:
    raw = RTC.read_bytes().strip()
    if raw.isdigit() and len(raw) <= 10 and 0 < int(raw) <= 0xffffffff:
      return int(raw)
  except OSError:
    pass
  return None


def _read_record(path):
  # Ignore truncated, corrupt, shared or redirected records. Don't block on a FIFO.
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
      meta = os.fstat(fd)
      if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077 or meta.st_size > 100:
        return None
      data = os.read(fd, 101)
    finally:
      os.close(fd)
  except FileNotFoundError:
    return None
  stamp, _, digest = data.rstrip(b"\n").partition(b" ")
  if hashlib.sha256(stamp).hexdigest().encode() != digest:
    return None
  return stamp


def load():
  stamp = _read_record(SAVED)
  if not stamp or not stamp.isdigit():
    return None
  utc = int(stamp)
  return utc if in_range(utc) else None


def rtc_anchor(saved):
  # A torn pair after power loss must not combine new UTC with an old counter.
  try:
    raw = _read_record(SAVED.with_suffix(".rtc"))
  except OSError:
    return None
  if raw:
    stamp, _, counter = raw.partition(b":")
    if stamp == str(saved).encode() and counter.isdigit() and 0 < int(counter) <= 0xffffffff:
      return int(counter)
  return None


def _write_record(path, stamp):
  # The checksum detects storage errors; it is not a source of clock trust.
  with tempfile.NamedTemporaryFile(dir=SAVED.parent, delete=False) as tmp:
    try:
      tmp.write(stamp + b" " + hashlib.sha256(stamp).hexdigest().encode() + b"\n")
      tmp.flush()
      os.fsync(tmp.fileno())
      os.replace(tmp.name, path)
    finally:
      Path(tmp.name).unlink(missing_ok=True)


def save(utc, rtc=None):
  if not in_range(utc):
    raise ValueError("UTC outside supported range")
  SAVED.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  stamp = str(int(utc)).encode()
  _write_record(SAVED, stamp)
  if rtc is not None:
    _write_record(SAVED.with_suffix(".rtc"), stamp + b":" + str(rtc).encode())
