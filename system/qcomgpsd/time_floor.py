"""Last verified UTC is a lower bound, never a fix or a current clock reference."""
import hashlib
import os
import stat
import tempfile
from pathlib import Path

from openpilot.common.time_helpers import MAX_DATE, min_date

SAVED = Path("/data/sunnypilot-gnss/last-verified.utc")
PROVISIONAL = Path("/dev/shm/eg25-time.provisional")


def pending():
  try:
    return PROVISIONAL.exists()
  except OSError:
    return True


def in_range(utc):
  return min_date().timestamp() < utc < MAX_DATE.timestamp()


def load():
  # Ignore truncated, corrupt, shared or redirected records. Don't block on a FIFO.
  try:
    fd = os.open(SAVED, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
  if not stamp.isdigit() or hashlib.sha256(stamp).hexdigest().encode() != digest:
    return None
  utc = int(stamp)
  return utc if in_range(utc) else None


def save(utc):
  if not in_range(utc):
    raise ValueError("UTC outside supported range")
  SAVED.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  stamp = str(int(utc)).encode()
  # The checksum detects storage errors; it is not a source of clock trust.
  with tempfile.NamedTemporaryFile(dir=SAVED.parent, delete=False) as tmp:
    try:
      tmp.write(stamp + b" " + hashlib.sha256(stamp).hexdigest().encode() + b"\n")
      tmp.flush()
      os.fsync(tmp.fileno())
      os.replace(tmp.name, SAVED)
    finally:
      Path(tmp.name).unlink(missing_ok=True)
