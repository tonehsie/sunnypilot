"""Background index of completed segments on the dedicated recording card only."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import tempfile

from openpilot.system.loggerd.recording_time import consistent_offset, read_timing, valid_utc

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
    routes = defaultdict(list)
    changed = False
    self.skipped = 0
    self.times = {}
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
          t = read_timing(root / name / "qlog.zst")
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
      except ValueError:
        offset = None
      for name in group:
        if offset is None or not valid_utc(rows[name][1] + offset):
          self.skipped += 1
          continue
        self.times[name] = rows[name][1] + offset
    return sorted(self.times, key=self.times.__getitem__)

  def unchanged(self, root, name):
    try:
      return self.rows[name][0] == fingerprint(Path(root), name)
    except (OSError, KeyError):
      return False


def preview():
  """Read-only inspection. Do not call either of the deleter entry points."""
  from datetime import datetime, timezone, timedelta
  from openpilot.system.loggerd.deleter import get_preserved_segments, min_available_percent, EXTERNAL_MIN_PERCENT
  from openpilot.common.hardware.hw import Paths

  root = Path(Paths.log_root())
  if min_available_percent(str(root)) != EXTERNAL_MIN_PERCENT or Path("/data/params/d/IsOffroad").read_text().strip() != "1":
    raise SystemExit("請確認已停妥、車機待機，且外接卡已掛載。")
  order = RecordingOrder(readonly=True)
  names = order.scan(root, os.listdir(root))
  preserved = get_preserved_segments(names)
  print(f"可判讀 {len(names)} 段，時間不明或異常 {order.skipped} 段。預覽前 5 筆，不會刪除：")
  shown = 0
  for name in sorted(names, key=lambda n: n in preserved):
    if not order.unchanged(root, name) or any((root / name).glob("*.lock")):
      continue
    when = datetime.fromtimestamp(order.times[name] // 10**9, timezone(timedelta(hours=8)))
    print(when.isoformat(), name, "保留優先" if name in preserved else "")
    shown += 1
    if shown == 5:
      break


if __name__ == "__main__":
  preview()
