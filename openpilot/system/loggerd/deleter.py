#!/usr/bin/env python3
import os
import time
import shutil
import subprocess
import threading
from pathlib import Path
from openpilot.common.hardware import AGNOS
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.config import get_available_bytes, get_available_percent
from openpilot.system.loggerd.recording_order import RecordingOrder, SEGMENT
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr

MIN_BYTES = 5 * 1024 * 1024 * 1024
MIN_PERCENT = 10
EXTERNAL_MIN_PERCENT = 2
EXTERNAL_TARGET_PERCENT = 3

DELETE_LAST = ['boot', 'crash']

PRESERVE_ATTR_NAME = 'user.preserve'
PRESERVE_ATTR_VALUE = b'1'
PRESERVE_COUNT = 5


def lower_priority():
  # Affect only this standalone deleter, never the manager or recording workers.
  try:
    if os.getpriority(os.PRIO_PROCESS, 0) < 10:
      os.setpriority(os.PRIO_PROCESS, 0, 10)
  except (AttributeError, OSError) as exc:
    cloudlog.warning(f"recording: lower CPU priority unavailable: {exc}")
  try:
    # Lowest best-effort class, not idle: cleanup must still progress while recording.
    subprocess.run(["ionice", "-c", "2", "-n", "7", "-p", str(os.getpid())], check=True, timeout=1)
  except (OSError, subprocess.SubprocessError) as exc:
    cloudlog.warning(f"recording: lower I/O priority unavailable: {exc}")


def min_available_percent(path: str) -> int:
  # Never reduce the system reserve on an unmounted or ambiguous path.
  if AGNOS:
    try:
      root = os.path.realpath(path)
      if root == "/data/media/0/realdata" and Path(root).is_mount() and os.stat(root).st_dev != os.stat("/data").st_dev:
        return EXTERNAL_MIN_PERCENT
    except OSError:
      pass
  return MIN_PERCENT


def indexing_scope() -> str | None:
  """Empty prefix = confirmed standby. Unknown state never starts speculative work."""
  try:
    state = Path("/data/params/d/IsOffroad").read_bytes()
    if state == b"1":
      return ""
    if state == b"0":
      route = Path("/data/params/d/CurrentRoute").read_text(encoding="ascii")
      if SEGMENT.fullmatch(route + "--0"):
        return route + "--"
  except (OSError, UnicodeError):
    pass
  return None


def warm_index(root, order, scope, device, stop):
  def keep_going():
    return (not stop.is_set() and indexing_scope() == scope and os.stat(root).st_dev == device
            and min_available_percent(root) == EXTERNAL_MIN_PERCENT)

  try:
    # Filter the names before any per-directory stats on the driving path.
    names = (name for name in os.listdir(root) if name.startswith(scope))
    return order.warm(root, names, stop, keep_going)
  except OSError:
    return False


def has_preserve_xattr(d: str) -> bool:
  return getxattr(os.path.join(Paths.log_root(), d), PRESERVE_ATTR_NAME) == PRESERVE_ATTR_VALUE


def get_preserved_segments(dirs_by_creation: list[str]) -> set[str]:
  # skip deleting most recent N preserved segments (and their prior segment)
  preserved = set()
  for n, d in enumerate(filter(has_preserve_xattr, reversed(dirs_by_creation))):
    if n == PRESERVE_COUNT:
      break
    date_str, _, seg_str = d.rpartition("--")

    # ignore non-segment directories
    if not date_str:
      continue
    try:
      seg_num = int(seg_str)
    except ValueError:
      continue

    # preserve segment and two prior
    for _seg_num in range(max(0, seg_num - 2), seg_num + 1):
      preserved.add(f"{date_str}--{_seg_num}")

  return preserved


def external_order(root, order, stop=None):
  dirs = listdir_by_creation(root)
  dated = order.scan(root, dirs, stop)
  if not dated and not order.undated:
    return [], set()
  known = set(dated)
  # A protected recording still being written can protect its two predecessors.
  other = [d for d in dirs if d not in known and "--" in d]
  preserved = get_preserved_segments(dated) | get_preserved_segments(other)
  # No timestamp to compare: retain the native segment order within this group.
  return [d for d in other if d in order.undated] + dated, preserved


def new_bookmark(root: str, name: str) -> bool:
  # loggerd sets the attribute in another process. A bookmark also covers
  # the two preceding segments, so refresh only these three possible markers.
  route, _, segment = name.rpartition("--")
  start = int(segment)
  for i in range(start, start + 3):
    path = os.path.join(root, f"{route}--{i}")
    try:
      prior = getxattr(path, PRESERVE_ATTR_NAME)
      if prior != PRESERVE_ATTR_VALUE and getxattr(path, PRESERVE_ATTR_NAME, refresh=True) == PRESERVE_ATTR_VALUE:
        return True
    except FileNotFoundError:
      if i == start:
        raise
  return False


def deletion_candidates(min_percent, order, stop=None, *, target=EXTERNAL_MIN_PERCENT, device=None):
  root = Paths.log_root()
  try:
    if min_percent == EXTERNAL_MIN_PERCENT:
      if device is None:
        device = os.stat(root).st_dev
      dirs, preserved = external_order(root, order, stop)
      if not dirs:
        cloudlog.warning("no completed recording segments; skipping cleanup")
        return
      if order.skipped:
        cloudlog.warning(f"unreadable or incomplete recording; skipped {order.skipped} segments")
    else:
      dirs = listdir_by_creation(root)
      preserved = get_preserved_segments(dirs)
  except OSError:
    cloudlog.warning("preservation state unavailable; skipping cleanup")
    return
  for name in sorted(dirs, key=lambda d: (d in DELETE_LAST, d in preserved)):
    try:
      if min_percent == EXTERNAL_MIN_PERCENT:
        if (stop and stop.is_set()) or min_available_percent(root) != EXTERNAL_MIN_PERCENT or os.stat(root).st_dev != device:
          return
        if not order.unchanged(root, name):
          continue
        free = get_available_bytes(default=-1)
        percent = get_available_percent(default=-1)
        # The extra headroom is not worth consuming a bookmarked segment.
        limit = min_percent if name in preserved else target
        if free < 0 or percent < 0 or (free >= MIN_BYTES and percent >= limit):
          return
        if name not in preserved and new_bookmark(root, name):
          return
      if not any(f.endswith(".lock") for f in os.listdir(os.path.join(root, name))):
        yield name
    except OSError:
      if min_percent == EXTERNAL_MIN_PERCENT:
        return
      continue


def deleter_step() -> tuple[bool, str | None]:
  min_percent = min_available_percent(Paths.log_root())
  out_of_bytes = get_available_bytes(default=MIN_BYTES + 1) < MIN_BYTES
  out_of_percent = get_available_percent(default=min_percent + 1) < min_percent
  out_of_space = out_of_percent or out_of_bytes
  if not out_of_space:
    return False, None

  order = RecordingOrder() if min_percent == EXTERNAL_MIN_PERCENT else None
  for delete_dir in deletion_candidates(min_percent, order):
    delete_path = os.path.join(Paths.log_root(), delete_dir)

    try:
      cloudlog.info(f"deleting {delete_path}")
      shutil.rmtree(delete_path)
      return True, delete_path
    except OSError:
      cloudlog.exception(f"issue deleting {delete_path}")
  return True, None


def deleter_thread(exit_event: threading.Event):
  order = None
  device = None
  pending = None
  last_scope = None
  next_warm = 0.
  while not exit_event.is_set():
    root = Paths.log_root()
    min_percent = min_available_percent(root)
    if min_percent == EXTERNAL_MIN_PERCENT:
      try:
        current = os.stat(root).st_dev
      except OSError:
        pending = None
        exit_event.wait(10)
        continue
      if order is None:
        device = current
        order = RecordingOrder()
      elif current != device:
        pending = None
        exit_event.wait(10)
        continue
    elif order is not None:
      # This process already saw the dedicated card. Its disappearance must not
      # switch a running clean-up session to the hidden internal directory.
      pending = None
      exit_event.wait(10)
      continue
    # A suspended iterator is a cleanup pass already started below the low
    # watermark. Each yield revalidates identity, free space and locks.
    threshold = EXTERNAL_TARGET_PERCENT if pending is not None else min_percent
    out_of_bytes = get_available_bytes(default=MIN_BYTES + 1) < MIN_BYTES
    out_of_percent = get_available_percent(default=threshold + 1) < threshold

    if out_of_percent or out_of_bytes:
      if pending is None:
        pending = deletion_candidates(min_percent, order, exit_event, target=EXTERNAL_TARGET_PERCENT, device=device)
      for delete_dir in pending:
        delete_path = os.path.join(Paths.log_root(), delete_dir)

        if Path(Paths.log_root_external()).is_mount():
          out_of_bytes_external = get_available_bytes(default=MIN_BYTES + 1, path_type="external") < MIN_BYTES
          out_of_percent_external = get_available_percent(default=MIN_PERCENT + 1, path_type="external") < MIN_PERCENT

          if out_of_percent_external or out_of_bytes_external:
            dirs_external = listdir_by_creation(Paths.log_root_external())

            # remove the earliest external directory we can
            for delete_dir_external in sorted(dirs_external):
              delete_path_external = os.path.join(Paths.log_root_external(), delete_dir_external)
              try:
                cloudlog.warning(f"deleting {delete_path_external}")
                shutil.rmtree(delete_path_external)
                break
              except OSError:
                cloudlog.exception(f"issue deleting {delete_path_external}")

          # move directory from internal to external
          path_external = os.path.join(Paths.log_root_external(), delete_dir)
          try:
            cloudlog.warning(f"moving {delete_path} to {path_external}")
            start = time.monotonic()
            shutil.move(delete_path, path_external)
            cloudlog.warning(f"moved {delete_path} to {path_external} in {time.monotonic() - start:.2f}s")
            break
          except Exception:
            cloudlog.error(f"issue moving {delete_path} to {path_external}")
            try:
              cloudlog.warning(f"deleting {delete_path}")
              shutil.rmtree(delete_path)
              break
            except OSError:
              cloudlog.exception(f"issue deleting {delete_path}")
          continue

        try:
          cloudlog.info(f"deleting {delete_path}")
          shutil.rmtree(delete_path)
          break
        except OSError:
          cloudlog.exception(f"issue deleting {delete_path}")
      else:
        pending = None
        exit_event.wait(10 if min_percent == EXTERNAL_MIN_PERCENT else .1)
        continue
      if order is None:
        pending = None  # retain native one-step internal and archive behavior
      exit_event.wait(.1)
    else:
      pending = None
      scope = indexing_scope() if order is not None else None
      if scope != last_scope:
        last_scope = scope
        # The manager initially publishes IsOffroad=1 even on a driving boot.
        next_warm = time.monotonic() + 5
      if scope is not None and time.monotonic() >= next_warm:
        complete = warm_index(root, order, scope, device, exit_event)
        next_warm = time.monotonic() + (600 if complete and not scope else 30)
      exit_event.wait(5 if scope is not None else 30)


def main():
  if min_available_percent(Paths.log_root()) == EXTERNAL_MIN_PERCENT:
    lower_priority()
  deleter_thread(threading.Event())


if __name__ == "__main__":
  main()
