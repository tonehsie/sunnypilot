"""Bounded, parked-only Sharan clock bootstrap. No CAN socket or modem access."""
import os
import re
from collections import deque
from heapq import nlargest
from statistics import median

import capnp
import zstandard as zstd

from openpilot.system.qcomgpsd import fix_history, pq_clock as pq, time_floor, xtra
from openpilot.system.qcomgpsd.sharan_clock import ROOT, NotParked, events


def guard():
  if not xtra.is_offroad() or xtra.DISABLE.exists() or time_floor.pending():
    raise NotParked


def boot_for(first, rows):
  # The card itself has no kernel boot UUID. Match the recorded first fix
  # to exactly one local receiver run (two independently rounded tenths).
  matches = [tag for t, tag in rows if abs(t - first) <= .2]
  return matches[0] if len(matches) == 1 else None


def sample(path, serial, vin, rows):
  pairs = pq.Pairs()
  offsets, clocks = [], deque(maxlen=120)
  fixes = deque(maxlen=pq.SAMPLES)
  first = start = identity = candidate = zero = None
  platform = False
  for i in range(1 + pq.TRAIN_SECONDS // 60):
    guard()
    segment = path.parent / f"{path.name[:-1]}{i}"
    end, init = None, False
    for event in events(segment / ("qlog.zst" if i else "rlog.zst"), training=True):
      kind = event.which()
      t = event.logMonoTime / 1e9
      if kind == "initData":
        meta = event.initData
        ids = {x.key: x.value for x in meta.params.entries if x.key in ("HardwareSerial", "CurrentBootlog")}
        boot = ids.get("CurrentBootlog", b"")
        if (init or not event.valid or meta.deviceType != "tizi" or ids.get("HardwareSerial") != serial or
            not re.fullmatch(rb"[0-9a-f]{8}--[0-9a-f]{10}", boot)):
          return None
        # Logger repeats the same route header in every qlog.
        if identity is None:
          identity = (event.logMonoTime, boot)
          start = t
        if identity != (event.logMonoTime, boot):
          return None
        init = True
      elif not init or end:
        return None
      elif kind == "sentinel" and event.valid and str(event.sentinel.type) in ("endOfSegment", "endOfRoute"):
        end = str(event.sentinel.type)
      elif kind == "carParams" and event.valid:
        cp = event.carParams
        if cp.carFingerprint != pq.SHARAN or (vin and cp.carVin != vin):
          return None
        platform = True
      elif kind == "can" and not i and event.valid:
        for c in event.can:
          if c.src in (0, 1) and c.address == pq.DIAGNOSE_1:
            # Missing CAN batches break a streak, but need not invalidate
            # a complete one. A conflicting tick after a match vetoes it.
            if offsets:
              raw = pq.relative(*pq.fields(c.dat))
              if raw is None or abs(raw - t - offsets[0]) > .35:
                return None
            pair = pairs.add(c.src, t, c.dat)
            if pair:
              offsets.append(pair[1])
      elif kind == "clocks" and event.valid:
        clocks.append(event.clocks.wallTimeNanos / 1e9 - t)
      elif kind == "gpsLocation":
        gps = event.gpsLocation
        if not (event.valid and gps.hasFix and gps.source == "qcomdiag" and gps.verticalAccuracy != 500):
          fixes.clear()
          continue
        if first is None:
          first = t
        if not start <= t <= start + pq.TRAIN_SECONDS:
          return None
        fixes.append((t, gps.unixTimestampMillis / 1000))
        if offsets and len(fixes) == pq.SAMPLES and not candidate:
          tag = boot_for(first, rows)
          if not tag:
            return None
          candidate = pq.fit(median(offsets), list(fixes), tag)
          if candidate:
            zero = median(u - t for t, u in fixes)
    if not end or not platform or not offsets or max(offsets)-min(offsets) > .35:
      return None
    if candidate and zero is not None and any(abs(clock - zero) <= 5 for clock in clocks):
      return candidate, identity[1]
    if end == "endOfRoute":
      return None
  return None


def backfill(params, root=ROOT):
  from opendbc.car.structs import CarParams
  guard()
  old = pq.load()
  saved = time_floor.load()
  serial = params.get("HardwareSerial")
  raw = params.get("CarParamsPersistent")
  if not saved or not serial or not raw or (old and old.qualified()) or root.resolve(strict=True) != root:
    return None
  with CarParams.from_bytes(raw) as cp:
    if cp.carFingerprint != pq.SHARAN:
      return None
    vin = cp.carVin
  rows = [(float(r["start_s"]) + float(r["diag_s"]), r["boot"]) for r in fix_history.read_rows()
          if re.fullmatch(r"B[0-9a-f]{12}", r["boot"]) and
          all(re.fullmatch(r"\d{1,8}\.\d", r[k]) for k in ("start_s", "diag_s"))]
  if len({tag for _, tag in rows}) < 2:
    return None
  latest = None
  for path in nlargest(6, (p for p in root.iterdir() if re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]{10}--0", p.name))):
    guard()
    try:
      found = sample(path, serial.encode(), vin, rows)
    except pq.ClockJump:
      return None
    except (OSError, ValueError, capnp.KjException, zstd.ZstdError):
      continue
    if not found:
      continue
    point, boot = found
    if not -5 <= saved - point.last <= 7 * pq.DAY:
      return None
    if latest is None:
      if saved - point.last > 2 * pq.DAY:
        return None
      # Preserve a newer live sample. It can only be completed with
      # history when the same boot is independently found in the logs.
      if old and (old.epoch != point.epoch or abs(old.adjust - point.adjust) > pq.MAX_CHANGE_MS):
        return None
      if old and old.last >= point.last:
        if old.boot != point.boot:
          return None
        point = old
      latest, latest_boot = point, boot
      continue
    if (point.last >= latest.last or point.epoch != latest.epoch or abs(point.adjust - latest.adjust) > pq.MAX_CHANGE_MS):
      return None  # Don't cherry-pick older samples around a clock change.
    if boot == latest_boot or point.boot == latest.boot:
      continue
    model = pq.combine(point, latest)
    if not model.qualified():
      continue
    guard()
    if (params.get("HardwareSerial") == serial and params.get("CarParamsPersistent") == raw
        and time_floor.load() == saved and pq.store(model, expected=old)):
      return model
    break
  return None


def main():
  from openpilot.common.params import Params
  from openpilot.common.swaglog import cloudlog
  os.nice(15)
  try:
    model = backfill(Params())
    result = f"checked correction_ms={model.adjust}" if model else "not_qualified"
    cloudlog.info(f"EG25 PQ: history {result}")
  except NotParked:
    cloudlog.info("EG25 PQ: history skipped")
    return
  except Exception as exc:
    cloudlog.warning(f"EG25 PQ: history skipped ({type(exc).__name__})")


if __name__ == "__main__":
  main()
