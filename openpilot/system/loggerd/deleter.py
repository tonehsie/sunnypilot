#!/usr/bin/env python3
import os
import time
import shutil
import threading
from pathlib import Path
from openpilot.common.hardware import AGNOS
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.config import get_available_bytes, get_available_percent
from openpilot.system.loggerd.recording_order import RecordingOrder
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr

MIN_BYTES = 5 * 1024 * 1024 * 1024
MIN_PERCENT = 10
EXTERNAL_MIN_PERCENT = 2

DELETE_LAST = ['boot', 'crash']

PRESERVE_ATTR_NAME = 'user.preserve'
PRESERVE_ATTR_VALUE = b'1'
PRESERVE_COUNT = 5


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


def deletion_candidates(min_percent, order, stop=None):
  root = Paths.log_root()
  try:
    if min_percent == EXTERNAL_MIN_PERCENT:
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
        if min_available_percent(root) != EXTERNAL_MIN_PERCENT or (stop and stop.is_set()):
          return
        if not order.unchanged(root, name):
          continue
        if get_available_bytes(default=MIN_BYTES) >= MIN_BYTES and get_available_percent(default=min_percent) >= min_percent:
          return
      if not any(f.endswith(".lock") for f in os.listdir(os.path.join(root, name))):
        yield name
    except OSError:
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
  while not exit_event.is_set():
    min_percent = min_available_percent(Paths.log_root())
    if min_percent == EXTERNAL_MIN_PERCENT:
      if order is None:
        order = RecordingOrder()
    elif order is not None:
      # This process already saw the dedicated card. Its disappearance must not
      # switch a running clean-up session to the hidden internal directory.
      exit_event.wait(10)
      continue
    out_of_bytes = get_available_bytes(default=MIN_BYTES + 1) < MIN_BYTES
    out_of_percent = get_available_percent(default=min_percent + 1) < min_percent

    if out_of_percent or out_of_bytes:
      for delete_dir in deletion_candidates(min_percent, order, exit_event):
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
        exit_event.wait(10 if min_percent == EXTERNAL_MIN_PERCENT else .1)
        continue
      exit_event.wait(.1)
    else:
      exit_event.wait(30)


def main():
  deleter_thread(threading.Event())


if __name__ == "__main__":
  main()
