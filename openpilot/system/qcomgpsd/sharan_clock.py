"""Manual Sharan PQ clock audit. No live CAN subscription, AT commands or clock writes."""
import datetime as dt
import os
import re
import stat
from collections import defaultdict
from heapq import nlargest
from itertools import pairwise
from pathlib import Path
from statistics import median

import capnp
import zstandard as zstd

from openpilot.cereal import log
from openpilot.system.qcomgpsd.pq_clock import DIAGNOSE_1, SHARAN, TAIPEI, DAY, TRAIN_SECONDS, fields, relative, status
from openpilot.system.qcomgpsd.xtra import is_offroad

ROOT = Path("/data/media/0/realdata")
MIB = 1024 * 1024


class NotParked(Exception):
  pass


def check_parked():
  if not is_offroad():
    raise NotParked


def events(path, *, training=False):
  check_parked()
  if path.parent.is_symlink() or (path.parent / "rlog.lock").exists():
    raise ValueError("not a closed segment")
  limit = (128 if path.name == "rlog.zst" else 16) * MIB
  with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
      raise ValueError("bad file")
    if training:
      # A reader can race the recorder between lock removal and zstd
      # finalization. Training must never accept a partial stream.
      if info.st_size > 32 * MIB or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ValueError("unsafe log")
      compressed = f.read(info.st_size)
      if len(compressed) != info.st_size or zstd.frame_content_size(compressed) > limit:
        raise ValueError("bad frame")
      check_parked()
      data = zstd.ZstdDecompressor(max_window_size=limit).decompress(compressed, max_output_size=limit, allow_extra_data=False)
      del compressed
    else:
      with zstd.ZstdDecompressor(max_window_size=limit).stream_reader(f) as stream:
        data = stream.read(limit + 1)
  if len(data) > limit:
    raise ValueError("oversize")
  for i, event in enumerate(log.Event.read_multiple_bytes(data)):
    if not i % 2048:
      check_parked()
    if training or event.valid:
      yield event


def enough(samples):
  # Five distinct timestamps, not five copies of one stale value.
  return len({int(u) for _, u in samples}) >= 5


def consistent(samples):
  if not enough(samples) or any(t < prev_t or u < prev_u for (prev_t, prev_u), (t, u) in pairwise(samples)):
    return False
  offsets = [u - t for t, u in samples]
  return max(offsets) - min(offsets) <= 1.5


def compare(samples, gps):
  if not consistent(samples):
    return "不連續或樣本不足"
  if not consistent(gps):
    return "缺GPS或參考不穩"
  # Project each GNSS timestamp back to the same boot using logMonoTime.
  # Never compare with file dates, host wall time or another route.
  reference = median(u - t for t, u in gps)
  deltas = [u - t - reference for t, u in samples]
  for zone, name in ((TAIPEI, "台灣"), (0, "UTC")):
    if all(abs(d - zone) <= 2 for d in deltas):
      return f"{name}相符 中位差={median(deltas)-zone:+.2f}s"
  return f"偏差 台灣={median(deltas)-TAIPEI:+.2f}s UTC={median(deltas):+.2f}s"


def time_only(times, gps):
  # Do not supply a missing date, even with a known time of day.
  if not enough(times):
    return "時分秒不推進或不足"
  if not consistent(gps):
    return "缺GPS或參考不穩"
  ref = median(u - t for t, u in gps) + TAIPEI
  diffs = [(u - t - ref + 43200) % 86400 - 43200 for t, u in times]
  if max(diffs) - min(diffs) > 1.5:
    return "日內差不穩"
  return f"僅時分秒 台灣日內差={median(diffs):+.2f}s"


def bus_report(bus, rows, gps):
  samples, times = [], []
  ignored = bad_date = bad_time = 0
  first_date = None
  for t, value in rows:
    if value is None:
      ignored += 1
      continue
    day, seconds = value
    first_date = first_date or day
    if seconds is not None:
      times.append((t, seconds))
    else:
      bad_time += 1
    try:
      days = (dt.date(*day) - dt.date(1970, 1, 1)).days
    except ValueError:
      bad_date += 1
      continue
    if seconds is not None:
      samples.append((t, days * 86400 + seconds))
  date = "{:04d}-{:02d}-{:02d}".format(*first_date) if first_date else "?"
  counts = f"bus={bus} 格式有效/收到={len(samples)}/{len(rows)} 舊或長度錯={ignored} 首日欄={date} 日期錯={bad_date} 時分秒錯={bad_time}"
  first = f"{samples[0][0]:.2f}" if samples else "?"
  fifth = "?"
  if consistent(samples):
    seen = set()
    for t, stamp in samples:
      seen.add(stamp)
      if len(seen) == 5:
        fifth = f"{t:.2f}"
        break
  result = compare(samples, gps) if samples else "無完整時間"
  if not samples and times:
    result += " " + time_only(times, gps)
    code = relative(first_date, 0)
    if code is not None:
      result += f" 相對日碼候選={code//DAY}"
  return f"{counts} 首見={rows[0][0]:.2f} 首完整={first} 第5秒值={fifth} {result}"


def route_report(path):
  route = path.name[:-3]
  fingerprint = set()
  buses = defaultdict(list)
  gps = []
  batches = 0
  first_gnss = prestart = None

  def reference(event, t):
    if event.which() == "carParams":
      fingerprint.add(event.carParams.carFingerprint)
    elif event.which() == "gpsLocation":
      fix = event.gpsLocation
      if fix.hasFix and fix.source == "qcomdiag" and fix.unixTimestampMillis > 0:
        gps.append((t, fix.unixTimestampMillis / 1000))

  for event in events(path / "rlog.zst"):
    t = event.logMonoTime / 1e9
    kind = event.which()
    if kind == "can":
      batches += 1
      for frame in event.can:
        if frame.address == DIAGNOSE_1 and frame.src in (0, 1, 2):
          try:
            value = fields(frame.dat)
          except ValueError:
            value = None
          buses[frame.src].append((t, value))
    elif kind == "logMessage" and prestart is None and "EG25 XTRA: prestart" in event.logMessage:
      prestart = t
    elif kind == "qcomGnss" and first_gnss is None:
      first_gnss = t
    elif kind in ("gpsLocation", "carParams"):
      reference(event, t)

  if not fingerprint:
    return ["缺車型紀錄"]
  if fingerprint != {SHARAN}:
    return ["非Sharan或車型不一致"]
  if not buses:
    return [f"首段 {batches} 批 CAN 未見 0x7D0" if batches else "缺 CAN 紀錄"]

  # qlog heavily decimates CAN. Use it ONLY to extend the same route's
  # native GNSS reference when the first full segment predates the fix.
  for i in range(1, TRAIN_SECONDS // 60 + 1):
    if enough(gps):
      break
    more = path.parent / f"{route}--{i}" / "qlog.zst"
    if not more.is_file():
      break
    for event in events(more):
      reference(event, event.logMonoTime / 1e9)
    if fingerprint != {SHARAN}:
      return ["非Sharan或車型不一致"]

  start = f"{prestart:.2f}" if prestart is not None else "?"
  gnss = f"{first_gnss:.2f}" if first_gnss is not None else "?"
  lines = [f"輔助首誌={start} 首GNSS={gnss}"]
  for bus, rows in sorted(buses.items()):
    lines.append(bus_report(bus, rows, gps))
  return lines


def report(root=ROOT):
  if not is_offroad():
    return "僅限待機時讀取行程。"
  try:
    paths = nlargest(3, (p for p in root.iterdir() if re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]{10}--0", p.name)))
  except OSError:
    paths = []
  if not paths:
    return "沒有可讀取的行程首段。"
  lines = ["Sharan MK2｜0x7D0｜各時點為開機後秒數，輔助首誌不是確切注時時刻", status()]
  for path in reversed(paths):
    try:
      result = route_report(path)
    except NotParked:
      lines.append("已離開待機，停止讀取。")
      break
    except (OSError, ValueError, capnp.KjException, zstd.ZstdError):
      result = ["紀錄缺失、使用中或無法解析"]
    lines.extend(f"{path.name[:8]} {s}" for s in result)
  lines.append("相符＝完整時間與同趟 GPS 差在 ±2 秒內。日內差不含日期，只供比對，不校時。未見不代表車上沒有。")
  return "\n".join(lines)


if __name__ == "__main__":
  print(report())
