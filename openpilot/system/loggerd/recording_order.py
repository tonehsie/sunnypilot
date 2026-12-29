"""Background index of completed segments on the dedicated recording card only."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from openpilot.system.loggerd.recording_time import ClockConflict, consistent_offset, read_timing, valid_utc

SEGMENT = re.compile(r"([0-9a-fA-F]{8}--[0-9a-fA-F]{10})--[0-9]+")
CACHE = Path("/data/sunnypilot-recording/.recording-times-v1.json")
LEGACY_CACHE = Path("/data/media/0") / CACHE.name


def private_cache_dir(directory: Path) -> bool:
  # The optional boot preparation may have timed out or rejected this path.
  try:
    info = directory.lstat()
    if not (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.geteuid() and info.st_gid == os.getegid()
            and directory.resolve(strict=True) == directory and info.st_dev == directory.parent.stat().st_dev):
      return False
    # A bind mount can have the same device number as /data.
    mounts = Path("/proc/self/mountinfo")
    if mounts.exists():
      target = os.fsencode(directory)
      with mounts.open("rb") as f:
        return not any(line.split()[4] == target for line in f)
    return not directory.is_mount()
  except (OSError, RuntimeError, IndexError):
    return False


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
    use_legacy = cache == CACHE
    if use_legacy and not private_cache_dir(cache.parent):
      cache = None
    sources = [cache] if cache else []
    if use_legacy:
      sources.append(LEGACY_CACHE)
    self.cache = None if readonly else cache
    self.migrate = False
    self.rows = {}
    self.times = {}
    self.undated = {}
    self.skipped = 0
    for source in sources:
      try:
        if source == LEGACY_CACHE and source.parent.resolve() != source.parent:
          continue
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size >= 8_000_000:
          continue
        rows = json.loads(source.read_bytes())
        if isinstance(rows, dict):
          self.rows = rows
          self.migrate = self.cache is not None and source != self.cache
          break
      except (OSError, ValueError, RuntimeError):
        continue

  def save(self):
    if not self.cache or (self.cache == CACHE and not private_cache_dir(self.cache.parent)):
      return
    try:
      with tempfile.NamedTemporaryFile(dir=self.cache.parent, mode="w", delete=False) as f:
        try:
          json.dump(self.rows, f, separators=(",", ":"))
          f.flush()
          os.replace(f.name, self.cache)
          self.migrate = False
        finally:
          Path(f.name).unlink(missing_ok=True)
    except (OSError, ValueError, RecursionError):
      pass  # A missing index can be rebuilt from qlogs.

  def _index(self, root, names, stop, *, keep_going=None):
    """Share validation between speculative indexing and a full deletion scan.

    A partial pass can add verified fingerprints, never publish a deletion order
    or drop rows belonging to routes it did not visit.
    """
    root = Path(root)
    rows = {}
    undated = {}
    changed = False
    self.skipped = 0
    scanned = 0
    for index, name in enumerate(names):
      if (stop and stop.is_set()) or (keep_going and index % 32 == 0 and not keep_going()):
        break
      if not SEGMENT.fullmatch(name):
        continue
      try:
        sig = fingerprint(root, name)
        if sig is None:
          continue
        row = self.rows.get(name)
        if not (isinstance(row, list) and len(row) == 3 and row[0] == sig and
                type(row[1]) is int and row[1] > 0 and
                (row[2] is None or (type(row[2]) is int and valid_utc(row[1] + row[2])))):
          if stop and scanned and scanned % 8 == 0 and stop.wait(0.04):
            break
          if keep_going and not keep_going():
            break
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
          self.rows[name] = row
          changed = True
          if scanned % 256 == 0:
            self.save()
        rows[name] = row
      except OSError:
        # Do not advance to newer footage if the card is intermittently unreadable.
        break
      except Exception:
        self.skipped += 1  # Damaged/incomplete qlog: do not infer age from its name.
    else:
      if keep_going is None:
        # Only a complete inventory is allowed to prune vanished segments.
        changed |= len(rows) != len(self.rows)
        self.rows = rows
      if self.migrate or changed:
        self.save()
      return rows, undated
    if changed:
      self.save()
    return None

  def warm(self, root, names, stop, keep_going) -> bool:
    return self._index(root, names, stop, keep_going=keep_going) is not None

  def scan(self, root, names, stop=None):
    self.times = {}
    self.undated = {}
    result = self._index(root, names, stop)
    if result is None:
      return []
    rows, undated = result
    routes = defaultdict(list)
    for name in rows:
      routes[name.rpartition("--")[0]].append(name)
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
