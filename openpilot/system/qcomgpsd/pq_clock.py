"""Sharan PQ relative clock. Estimates are only for a cold EG25, never system UTC."""
import fcntl
import os
import re
import subprocess
import sys
import time
from collections import deque
from itertools import pairwise
from statistics import median
from typing import NamedTuple

from openpilot.system.qcomgpsd import time_floor

SHARAN = "VOLKSWAGEN_SHARAN_MK2"
DIAGNOSE_1 = 0x7D0
TAIPEI = 8 * 3600
DAY = 86400
SAMPLES = 5
MAX_CORRECTION_MS = 60000
MAX_CHANGE_MS = 2000
TRAIN_SECONDS = 30 * 60


def fields(data):
  # vw_pq.dbc Diagnose_1, little endian. Bit 63 is DI1_Zeit_alt; bit 62
  # refers to mileage only. The message does NOT encode a time zone.
  if len(data) != 8 or data[7] & 0x80:
    raise ValueError("stale or malformed")
  n = int.from_bytes(data, "little")
  day = 2000 + ((n >> 28) & 127), (n >> 35) & 15, (n >> 39) & 31
  h, m, s = (n >> 44) & 31, (n >> 49) & 63, (n >> 55) & 63
  seconds = h * 3600 + m * 60 + s if h < 24 and m < 60 and s < 60 else None
  return day, seconds


def relative(day, seconds):
  # Month 14: observed relative-date encoding. Not a Gregorian date or a
  # known epoch. Do not unwrap the high bits after battery loss/rollover.
  year, month, low = day
  count = ((year - 2000) << 5) | low
  if month == 14 and 0 < count < 4095 and seconds is not None and 0 <= seconds < DAY:
    return count * DAY + seconds
  return None


class Pairs:
  """Keep only consecutive ticks mirrored on the two observed physical buses."""
  def __init__(self):
    self.rows = [deque(maxlen=SAMPLES), deque(maxlen=SAMPLES)]
    self.generation = 0

  def add(self, bus, t, data):
    try:
      raw = relative(*fields(data))
    except ValueError:
      raw = None
    row, other = self.rows[bus], self.rows[1-bus]
    if raw is None or (other and abs(other[-1][0]-t) <= .2 and other[-1][1] != raw):
      self.clear()
      return None
    if row and (raw != row[-1][1] + 1 or abs(t - row[-1][0] - 1) > .25):
      self.clear()
    row.append((t, raw))
    left, right = self.rows
    if len(left) < SAMPLES or len(right) < SAMPLES or left[-1][1] != right[-1][1]:
      return None
    if any(a != b or abs(ta-tb) > .2 for (ta, a), (tb, b) in zip(left, right, strict=True)):
      self.clear()
      return None
    offsets = [v - u for rows in self.rows for u, v in rows]
    if max(offsets) - min(offsets) <= .35:
      return t, median(offsets)
    self.clear()
    return None

  def clear(self):
    self.generation += 1
    for row in self.rows:
      row.clear()


class Model(NamedTuple):
  epoch: int    # Taiwan-local Unix day corresponding to relative day zero
  adjust: int   # milliseconds to ADD to the vehicle time
  prior: int    # UTC of an independent check on a different day, or zero
  last: int     # latest valid qcomdiag sample, UTC
  boot: str

  def qualified(self):
    return (self.prior > 0 and 6 * 3600 <= self.last - self.prior <= 7 * DAY
            and (self.last + TAIPEI) // DAY > (self.prior + TAIPEI) // DAY
            and (self.last + TAIPEI - self.adjust/1000) // DAY > (self.prior + TAIPEI - self.adjust/1000) // DAY)

  def estimate(self, offset):
    return offset + self.epoch * DAY - TAIPEI + self.adjust / 1000


def model_path():
  return time_floor.SAVED.with_suffix(".sharan")


def live_path():
  return time_floor.PROVISIONAL.with_suffix(".sharan")


def load():
  try:
    raw = time_floor._read_record(model_path())
    if raw:
      version, epoch, adjust, prior, last, tag = raw.decode("ascii").split(":")
      model = Model(int(epoch), int(adjust), int(prior), int(last), tag)
      if (version == "1" and re.fullmatch(r"B[0-9a-f]{12}", tag) and 0 < model.epoch < 30000
          and abs(model.adjust) <= MAX_CORRECTION_MS and time_floor.in_range(model.last)
          and (not model.prior or (model.qualified() and time_floor.in_range(model.prior)))):
        return model
  except (OSError, ValueError, OverflowError):
    pass
  return None


class ClockJump(ValueError):
  pass


def fit(offset, fixes, tag):
  """Project both series to boot zero. Split the residual *after* compensating
  for time of day so a slow cluster clock across local midnight cannot add a day.
  """
  if len(fixes) < SAMPLES or not re.fullmatch(r"B[0-9a-f]{12}", tag):
    return None
  for (t0, g0), (t1, g1) in pairwise(fixes):
    if not (.65 <= t1-t0 <= 1.35 and .8 <= g1-g0 <= 1.2):
      return None
  utc = [stamp - t for t, stamp in fixes]
  if max(utc) - min(utc) > .5:
    return None
  last = int(fixes[-1][1])
  if not time_floor.in_range(last):
    return None
  gap = median(utc) + TAIPEI - offset
  epoch = round(gap / DAY)
  adjust = round(1000 * (gap - epoch * DAY))
  if not 0 < epoch < 30000 or abs(adjust) > MAX_CORRECTION_MS:
    raise ClockJump("implausible clock correction")
  # Stay clear of either side of local midnight: the CAN day could
  # still be yesterday even though the satellite day has advanced.
  if not 65 < (last + TAIPEI) % DAY < DAY-65:
    return None
  return Model(epoch, adjust, 0, last, tag)


def combine(old, sample):
  epoch, adjust, _, last, tag = sample
  prior = 0
  if old and old.epoch == epoch and abs(old.adjust - adjust) <= MAX_CHANGE_MS and 0 < last-old.last <= 7*DAY:
    if tag == old.boot:
      return old
    # A same-day restart cannot establish a second day or erase an older
    # qualifying observation. Never extrapolate a frequency from two trips.
    for reference in (old.last, old.prior):
      if Model(epoch, adjust, reference, last, tag).qualified():
        prior = reference
        break
    if not prior and last - old.last < 6 * 3600:
      return old
  return sample._replace(prior=prior)


def store(model, *, expected):
  # Live training and the parked importer can finish concurrently. Lock
  # only the compare-and-replace, never a log scan or receiver operation.
  model_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  fd = os.open(model_path().parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if load() != expected:
      return False
    if model is None:
      model_path().unlink(missing_ok=True)
    else:
      time_floor._write_record(model_path(), ("1:" + ":".join(map(str, model))).encode())
    return True
  finally:
    os.close(fd)


def learn(offset, fixes, tag):
  try:
    sample = fit(offset, fixes, tag)
  except ClockJump:
    old = load()
    if old:
      store(None, expected=old)
    return None
  if not sample:
    return None
  old = load()
  model = combine(old, sample)
  return model if model == old or store(model, expected=old) else None


def _sharan(params, key, *, allow_fixed=False):
  from opendbc.car.structs import CarParams
  raw = params.get(key)
  if not raw:
    # On some boots card publishes the current fingerprint *after* GNSS.
    # The explicit platform selection can bridge this gap only for a
    # previously identified and calibrated car. Never override a mismatch.
    return allow_fixed and (params.get("CarPlatformBundle") or {}).get("platform") == SHARAN
  with CarParams.from_bytes(raw) as cp:
    return cp.carFingerprint == SHARAN


def hint_offset(now, saved):
  """Only a live, this-boot estimate. No CAN socket or waiting in qcomgpsd."""
  from openpilot.system.qcomgpsd.fix_history import boot_tag
  try:
    sample = time_floor._read_record(live_path())
    model = load()
    if not sample or not model or not model.qualified():
      return None
    tag, tick, rel_ms = sample.decode("ascii").split(":")
    if not re.fullmatch(r"B[0-9a-f]{12}", tag) or tag != boot_tag() or tag == model.boot or not 0 <= now - int(tick)/1000 <= 2:
      return None
    offset = model.estimate(int(rel_ms) / 1000)
    utc = offset + now
    if (time_floor.in_range(utc) and model.last <= saved + 930 and now + 2 <= utc - saved <= DAY
        and now + 2 <= utc - model.last <= 2 * DAY):
      return offset
  except (ValueError, OSError, OverflowError):
    pass
  return None


def status():
  model = load()
  if model is None:
    return "Sharan 車鐘：尚無合格配對"
  label = "已跨日核對" if model.qualified() else "待另一次跨日核對"
  return f"Sharan 車鐘：{label}｜學習補償 {model.adjust/1000:+.3f}s（僅接收器備援）"


def _capture(params, messaging, tag, disabled, log):
  # A private non-conflating subscriber: the 1 Hz frame can be anywhere in
  # the 100 Hz batches. Stop sampling promptly; never touch card's reader.
  sock = messaging.sub_sock("can", timeout=250)
  pairs = Pairs()
  result = None
  live = live_path()
  live.unlink(missing_ok=True)
  model = load()
  deadline = min(180., time.monotonic() + 45.)
  while time.monotonic() < deadline:
    event = messaging.recv_one(sock)
    now = time.monotonic()
    if event is None or not event.valid or not 0 <= now - event.logMonoTime/1e9 <= .5:
      if result is not None:
        live.unlink(missing_ok=True)
        result = None
      if event is None and disabled.exists():
        return None
      pairs.clear()
      continue
    t = event.logMonoTime / 1e9
    for frame in event.can:
      if frame.address != DIAGNOSE_1 or frame.src not in (0, 1):
        continue
      if disabled.exists():
        live.unlink(missing_ok=True)
        return None
      previous = pairs.generation
      pair = pairs.add(frame.src, t, frame.dat)
      if previous != pairs.generation and result is not None:
        live.unlink(missing_ok=True)
        result = None
      if not pair:
        continue
      if result is None:
        log.info(f"EG25 PQ: paired bus=0/1 boot={t:.2f}s")
      result = pair
      if not model or not model.qualified() or live.with_suffix(".hint-used").exists():
        return pair
      # No reason to keep processing high-rate CAN on a healthy boot.
      if time_floor.reset_floor(now, time.time()) is None:  # noqa: TID251 - compare against the provisional date
        if now >= 12:
          return pair
        continue
      if _sharan(params, "CarParams", allow_fixed=True):
        time_floor._write_record(live, f"{tag}:{int(t*1000)}:{round(pair[1]*1000)}".encode())
      else:
        live.unlink(missing_ok=True)
  return result if result and 0 <= time.monotonic() - result[0] <= 2 else None


def _train(params, messaging, tag, pair, disabled, log):
  sock = messaging.sub_sock("gpsLocation", conflate=True, timeout=1000)
  fixes = deque(maxlen=SAMPLES)
  while time.monotonic() - pair[0] < TRAIN_SECONDS and not disabled.exists():
    event = messaging.recv_one(sock)
    if event is None:
      continue
    gps = event.gpsLocation
    t = event.logMonoTime / 1e9
    if not (event.valid and gps.hasFix and gps.source == "qcomdiag" and gps.verticalAccuracy != 500
            and 0 <= time.monotonic()-t < 1 and 0 <= t-pair[0] <= TRAIN_SECONDS):
      fixes.clear()
      continue
    stamp = gps.unixTimestampMillis / 1000
    if not time_floor.in_range(stamp):
      fixes.clear()
      continue
    fixes.append((t, stamp))
    if len(fixes) < SAMPLES or time_floor.pending():
      continue
    if not _sharan(params, "CarParams"):
      return
    # A current verified checkpoint must agree with the independent native
    # fixes. Never fit to a floor date, a system timestamp or a CAN hint.
    saved = time_floor.load()
    if saved is None or not -5 <= stamp - saved <= min(930, t+5):
      continue
    model = learn(pair[1], list(fixes), tag)
    if model:
      log.info(f"EG25 PQ: learned checked={model.qualified()} correction_ms={model.adjust}")
      return
  if not disabled.exists():
    log.info("EG25 PQ: learning window ended without a checked GPS sequence")


def observe(disabled, log):
  """One bounded observer per timed process. No filesystem scans or CAN writes."""
  try:
    from openpilot.cereal import messaging
    from openpilot.common.params import Params
    from openpilot.system.qcomgpsd.fix_history import boot_tag
    params = Params()
    tag = boot_tag()
    if tag == "?" or disabled.exists() or not _sharan(params, "CarParamsPersistent"):
      return
    pair = _capture(params, messaging, tag, disabled, log)
    if pair:
      _train(params, messaging, tag, pair, disabled, log)
  except Exception as exc:
    log.warning(f"EG25 PQ: optional clock unavailable ({type(exc).__name__})")


class HistoryJob:
  """Poll a separate low-priority reader. No file scans in timed or qcomgpsd."""
  def __init__(self):
    self.since = self.child = None
    self.done = False

  def tick(self, parked, params):
    now = time.monotonic()
    if self.child is not None:
      if self.child.poll() is not None:
        self.child = None
      elif not parked or now - self.started >= 45:
        self.child.kill()
      return
    if self.done:
      return
    if not parked:
      self.since = None
    elif self.since is None:
      self.since = now
    elif now >= 60 and now - self.since >= 20:
      self.done = True
      model = load()
      if (model and model.qualified()) or not _sharan(params, "CarParamsPersistent"):
        return
      self.started = now
      self.child = subprocess.Popen([sys.executable, "-B", "-m", "openpilot.system.qcomgpsd.pq_history"])
