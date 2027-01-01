"""Verified UTC plus a read-only RTC counter for provisional 3X boot time."""
import datetime as dt
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import NamedTuple

from openpilot.common.time_helpers import MAX_DATE, min_date

SAVED = Path("/data/sunnypilot-gnss/last-verified.utc")
PROVISIONAL = Path("/dev/shm/eg25-time.provisional")
RTC = Path("/sys/class/rtc/rtc0/since_epoch")
MAX_RTC_GAP = 7 * 86400
HINT_MAX_ERROR = 2


class HintTier(NamedTuple):
  hours: int
  tight_checks: int
  min_age: int
  tick_tolerance: float
  wall_tolerance: float


TIERS = (HintTier(12, 0, 2, 1.5, 2), HintTier(24, 0, 4, 1.5, 2),
         HintTier(48, 2, 6, 1.25, 1.5), HintTier(72, 3, 10, 1.1, 1))
HINT_MAX_GAP = TIERS[-1].hours * 3600


def pending():
  try:
    return PROVISIONAL.exists()
  except OSError:
    return True


def in_range(utc):
  # timed compares these naive date limits with UTC, not the display timezone.
  return min_date().replace(tzinfo=dt.UTC).timestamp() < utc < MAX_DATE.replace(tzinfo=dt.UTC).timestamp()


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
      if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077 or meta.st_size > 128:
        return None
      data = os.read(fd, 129)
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


def _anchor(saved):
  # A torn pair after power loss must not combine new UTC with an old counter.
  try:
    raw = _read_record(SAVED.with_suffix(".rtc"))
  except OSError:
    raw = None
  if raw:
    stamp, _, rest = raw.partition(b":")
    counter, _, check = rest.partition(b":")
    if stamp == str(saved).encode() and counter.isdigit() and 0 < int(counter) <= 0xffffffff:
      # Legacy :checked means <=2 s, not necessarily <=1 s.
      flag, _, streak = check.partition(b":")
      if flag == b"checked" and streak in (b"", b"0", b"1", b"2", b"3"):
        return int(counter), True, int(streak or b"0")
      return int(counter), False, 0
  return None, False, 0


def rtc_anchor(saved, *, checked=False):
  counter, qualified, _ = _anchor(saved)
  return counter if qualified or not checked else None


def _write_record(path, stamp):
  # The checksum detects storage errors; it is not a source of clock trust.
  with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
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
  # Only two verified UTC checkpoints can qualify an anchor. Old-style pairs
  # still support the date floor, but do not authorize a receiver time hint.
  checked = False
  streak = 0
  if rtc is not None:
    try:
      previous = load()
      counter, was_checked, past = _anchor(previous) if previous is not None else (None, False, 0)
      if counter is not None:
        elapsed = int(utc) - previous
        error = abs(rtc - counter - elapsed)
        checked = 60 <= elapsed <= MAX_RTC_GAP and error <= HINT_MAX_ERROR
        if checked and error <= 1:
          streak = min(3, past + 1)
        elif was_checked and 0 <= elapsed < 60 and rtc >= counter and error <= 1:
          # Parking can coincide with a scheduled checkpoint. Don't count
          # a short interval as another independent check or erase history.
          checked, streak = True, past
    except OSError:
      pass
  _write_record(SAVED, stamp)
  if rtc is not None:
    suffix = f":checked:{streak}" if checked else ""
    _write_record(SAVED.with_suffix(".rtc"), stamp + f":{rtc}{suffix}".encode())
  return checked, streak


def hint_tier(gap):
  if 0 < gap <= HINT_MAX_GAP:
    return next(tier for tier in TIERS if gap <= tier.hours * 3600)
  return None


def record_hint(saved, target, boot):
  """Only after the two ticking RTC samples and the existing parked restore."""
  anchor, checked, streak = _anchor(saved)
  gap = target - saved
  tier = hint_tier(gap)
  if checked and tier and streak >= tier.tight_checks and gap >= boot - 2 and pending():
    # Keep the provisional marker in place. Its payload expires with this boot.
    _write_record(PROVISIONAL, f"{target}:{anchor+gap}:{int(boot*1000)}:{gap}:{streak}".encode())
    return True
  return False


def _hint(boot, wall, *, replay):
  try:
    raw = _read_record(PROVISIONAL)
    if not raw or boot > 180:
      return None
    target, counter, tick_ms, gap, streak = map(int, raw.split(b":"))
    age = boot - tick_ms / 1000
    tier = hint_tier(gap + age)
    if not tier or not tier.tight_checks <= streak <= 3 or not tier.min_age <= age <= 120:
      return None
    rtc = read_rtc()
    if rtc is None or rtc <= counter or abs(rtc - counter - age) > tier.tick_tolerance:
      return None
    estimate = target + age
    if not (in_range(estimate) and abs(estimate - wall) <= tier.wall_tolerance):
      return None
    if replay:
      # Check the stricter tier if whole-second RTC ticks and monotonic age
      # straddle a boundary. A reset or a replaced UTC/RTC pair vetoes reuse.
      tier = hint_tier(gap + max(age, rtc - counter))
      if not tier or tier.hours > 24 or age < tier.min_age or tick_ms < 0 or gap <= 0 or gap < tick_ms / 1000 - 2:
        return None
      if tier.hours == 24 and (streak < 2 or abs(rtc - counter - age) > 1.25 or abs(estimate - wall) > 1.5):
        return None
      saved = load()
      if saved != target - gap or _anchor(saved) != (counter - gap, True, streak):
        return None
    return estimate, tier.hours
  except (OSError, ValueError, OverflowError):
    pass
  return None


def receiver_hint(boot, wall):
  """Optional prestart estimate, never a source of verified UTC."""
  sample = _hint(boot, wall, replay=False)
  return sample[0] if sample else None


def replay_tier(boot, wall):
  """Clock eligibility for a previously confirmed file, not permission to upload."""
  sample = _hint(boot, wall, replay=True)
  return sample[1] if sample else None


def reset_floor(boot, wall):
  """Last verified lower bound, never an estimate of the current time.

  Only consider a cold, near-zero counter below the previous
  anchor. A missing sample, an unqualified RTC hint or an old floor isn't
  by itself evidence that the counter reset.
  """
  try:
    if not 0 < boot <= 180:
      return None
    meta = PROVISIONAL.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077
        or meta.st_nlink != 1 or meta.st_size != 0):
      return None
    saved = load()
    if saved is None or not -2 <= wall - saved <= boot + 2:
      return None
    anchor = rtc_anchor(saved)
    counter = read_rtc()
    if anchor and counter and boot - 2 <= counter <= boot + 60 and counter < anchor:
      return saved
  except OSError:
    pass
  return None
