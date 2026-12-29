"""Background index of completed segments on the dedicated recording card only."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import tempfile

from openpilot.system.loggerd.recording_time import ClockConflict, consistent_offset, read_timing, valid_utc

SEGMENT = re.compile(r"([0-9a-fA-F]{8}--[0-9a-fA-F]{10})--[0-9]+")
CACHE = Path("/data/media/0/.recording-times-v1.json")


def fingerprint(root, name):
  # ctime is an invalidation token only; it is never a sort key.
  path = root / name
  if path.is_symlink() or (path / "rlog.lock").exists():
    return None
  log = path / "qlog.zst"
  if log.is_symlink() or not log.is_file():
    return None
  st = log.stat()
  return [st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns]


class RecordingOrder:
  def __init__(self, cache=CACHE, *, readonly=False):
    self.cache = None if readonly else cache
    self.rows = {}
    self.times = {}
    self.undated = {}
    self.skipped = 0
    try:
      if cache and cache.stat().st_size < 8_000_000:
        rows = json.loads(cache.read_bytes())
        if isinstance(rows, dict):
          self.rows = rows
    except (OSError, ValueError, RecursionError):
      pass

  def save(self):
    if not self.cache:
      return
    try:
      with tempfile.NamedTemporaryFile(dir=self.cache.parent, mode="w", delete=False) as f:
        try:
          json.dump(self.rows, f, separators=(",", ":"))
          f.flush()
          os.replace(f.name, self.cache)
        finally:
          Path(f.name).unlink(missing_ok=True)
    except (OSError, ValueError, RecursionError):
      pass  # A missing index can be rebuilt from qlogs.

  def scan(self, root, names, stop=None):
    root = Path(root)
    rows = {}
    undated = {}
    routes = defaultdict(list)
    changed = False
    self.skipped = 0
    self.times = {}
    self.undated = {}
    scanned = 0
    for name in names:
      match = SEGMENT.fullmatch(name)
      if not match:
        continue
      try:
        sig = fingerprint(root, name)
        if sig is None:
          continue
        row = self.rows.get(name)
        if not (isinstance(row, list) and len(row) == 3 and row[0] == sig and
                type(row[1]) is int and row[1] > 0 and
                (row[2] is None or (type(row[2]) is int and valid_utc(row[1] + row[2])))):
          if stop and (stop.is_set() or (scanned and scanned % 8 == 0 and stop.wait(0.04))):
            if changed:
              self.rows.update(rows)
              self.save()
            return []
          scanned += 1
          try:
            t = read_timing(root / name / "qlog.zst")
          except ClockConflict:
            # A complete log, but its incompatible clocks cannot anchor a route.
            if sig == fingerprint(root, name):
              undated[name] = sig
            continue
          if sig != fingerprint(root, name):
            continue
          row = [sig, t.first, t.offset]
          changed = True
          if scanned % 256 == 0:
            self.rows.update(rows)
            self.save()
        rows[name] = row
        routes[match[1]].append(name)
      except OSError:
        # Do not advance to newer footage if the card is intermittently unreadable.
        return []
      except Exception:
        self.skipped += 1  # Damaged/incomplete qlog: do not infer age from its name.
    if len(rows) != len(self.rows):
      changed = True
    self.rows = rows
    if changed:
      self.save()

    for group in routes.values():
      try:
        offset = consistent_offset(rows[name][2] for name in group)
      except ClockConflict:
        offset = None
      for name in group:
        if offset is None or not valid_utc(rows[name][1] + offset):
          undated[name] = rows[name][0]
          continue
        self.times[name] = rows[name][1] + offset
    # Publish only after a successful scan. No partial cleanup on I/O failure.
    self.undated = undated
    return sorted(self.times, key=self.times.__getitem__)

  def unchanged(self, root, name):
    try:
      expected = self.undated[name] if name in self.undated else self.rows[name][0]
      return expected == fingerprint(Path(root), name)
    except (OSError, KeyError):
      return False


def preview():
  """Read-only inspection. Do not call either of the deleter entry points."""
  from datetime import datetime, timezone, timedelta
  from openpilot.system.loggerd.deleter import external_order, min_available_percent, EXTERNAL_MIN_PERCENT
  from openpilot.common.hardware.hw import Paths

  root = Path(Paths.log_root())
  if min_available_percent(str(root)) != EXTERNAL_MIN_PERCENT or Path("/data/params/d/IsOffroad").read_text().strip() != "1":
    raise SystemExit("請確認已停妥、車機待機，且外接卡已掛載。")
  order = RecordingOrder(readonly=True)
  names, preserved = external_order(root, order)
  print(f"已知時間 {len(order.times)} 段，時間不明 {len(order.undated)} 段，異常略過 {order.skipped} 段。預覽前 5 筆，不會刪除：")
  shown = 0
  for name in sorted(names, key=lambda n: n in preserved):
    if not order.unchanged(root, name) or any((root / name).glob("*.lock")):
      continue
    when = "時間不明" if name in order.undated else datetime.fromtimestamp(order.times[name] // 10**9, timezone(timedelta(hours=8))).isoformat()
    print(when, name, "保留優先" if name in preserved else "")
    shown += 1
    if shown == 5:
      break


if __name__ == "__main__":
  preview()
