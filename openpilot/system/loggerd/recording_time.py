"""Recover UTC from recorded clock samples and camera frame indices, never directory dates."""
from statistics import median_low
from typing import NamedTuple

import zstandard as zstd

NS = 1_000_000_000
MAX_LOG = 64 * 1024 * 1024
INDICES = frozenset(("narrowRoadEncodeIdx", "wideRoadEncodeIdx", "cabinEncodeIdx", "qNarrowRoadEncodeIdx"))


class Timing(NamedTuple):
  first: int
  offset: int | None


class ClockConflict(ValueError):
  """A complete segment has incompatible time sources."""


def valid_utc(t):
  return 1704067200 * NS <= t < 4102444800 * NS  # 2024 .. 2099; reject factory/epoch values


def consistent_offset(samples):
  offsets = [v for v in samples if v is not None]
  if not offsets:
    return None
  if max(offsets) - min(offsets) > 3 * NS:
    raise ClockConflict("inconsistent clock anchors")
  return median_low(offsets)


def read_timing(path):
  from openpilot.cereal import log
  # Logger writes a single Zstd frame. A streaming reader can silently return a
  # usable prefix between removal of rlog.lock and the final compressed block.
  with path.open("rb") as f:
    compressed = f.read(MAX_LOG + 1)
  if not compressed or len(compressed) > MAX_LOG or zstd.frame_content_size(compressed) > MAX_LOG:
    raise ValueError("bad qlog size")
  data = zstd.ZstdDecompressor().decompress(compressed, max_output_size=MAX_LOG, allow_extra_data=False)

  first = start = 0
  clocks, gps = [], []
  for event in log.Event.read_multiple_bytes(data):
    kind = event.which()
    if kind in INDICES:
      idx = getattr(event, kind)
      ts = idx.timestampSof or idx.timestampEof
      if not ts or abs(ts - event.logMonoTime) > 5 * NS:
        raise ValueError("bad frame timestamp")
      if not first or ts < first:
        first = ts
    elif kind == "sentinel" and str(event.sentinel.type) in ("startOfRoute", "startOfSegment"):
      start = event.logMonoTime
    elif kind == "clocks" and event.valid:
      utc = event.clocks.wallTimeNanos
      if valid_utc(utc):
        clocks.append(utc - event.logMonoTime)
    elif kind in ("gpsLocation", "gpsLocationExternal") and event.valid:
      fix = getattr(event, kind)
      utc = fix.unixTimestampMillis * 1_000_000
      if fix.hasFix and valid_utc(utc):
        gps.append(utc - event.logMonoTime)

  # initData repeats the *route* start and may contain an unverified cold-boot date.
  if not (first or start):
    raise ValueError("missing frame index or segment start")
  if first and start and abs(first - start) > 120 * NS:
    raise ValueError("unrelated segment and frames")
  offset = consistent_offset(clocks or gps)
  if clocks and gps:
    consistent_offset([offset, consistent_offset(gps)])
  return Timing(first or start, offset)
