"""Exercise actual deletion functions with fake storage and mocked file mutations."""

import ast
import os
from pathlib import Path
import posixpath
import subprocess
from types import SimpleNamespace as NS

import pytest

from openpilot.system.loggerd import deleter, xattr_cache
from openpilot.system.loggerd.recording_order import SEGMENT


ROOT = Path(__file__).resolve().parents[3]
LOG_ROOT = "/data/media/0/realdata"
ARCHIVE_ROOT = "/mnt/external_realdata"
OLD = "00000001--0123456789--0"
CURRENT = "00000002--fedcba9876--0"


class Storage:
  def __init__(self, mocker, root=LOG_ROOT, external=True, archive=False, pc=False):
    self.root = root
    self.pc = pc
    self.mounts = {root} if external else set()
    if archive:
      self.mounts.add(ARCHIVE_ROOT)
    self.devices = {"/data": 1, root: 2 if external else 1, ARCHIVE_ROOT: 3}
    self.percent = {root: 3.0, ARCHIVE_ROOT: 3.0, "/data": 40.0}
    self.bytes = {root: 20 * 1024**3, ARCHIVE_ROOT: 20 * 1024**3}
    self.stat_error = False
    self.vfs_error = False
    self.realpath_error = False
    self.aliases = {}
    self.locked = {CURRENT}
    self.preserved = set()
    self.offroad = b""
    self.route = ""
    self.dirs = {root: [OLD, CURRENT], ARCHIVE_ROOT: [OLD]}
    self.logger = mocker.Mock()
    self.shutil = NS(rmtree=mocker.Mock(), move=mocker.Mock())
    self.percent_calls = []
    self.byte_calls = []

  def realpath(self, path):
    if self.realpath_error:
      raise OSError("path lookup failed")
    path = posixpath.normpath(path)
    return self.aliases.get(path, path)

  def stat(self, path):
    if self.stat_error:
      raise OSError("device lookup failed")
    return NS(st_dev=self.devices[path])

  def available_percent(self, default, path_type="internal"):
    self.percent_calls.append((path_type, default))
    if self.vfs_error:
      return default
    return self.percent[self.root if path_type == "internal" else ARCHIVE_ROOT]

  def available_bytes(self, default, path_type="internal"):
    self.byte_calls.append((path_type, default))
    if self.vfs_error:
      return default
    return self.bytes[self.root if path_type == "internal" else ARCHIVE_ROOT]

  def load(self):
    path = ROOT / "system/loggerd/deleter.py"
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.Assign, ast.FunctionDef))]
    attrs = {}

    def getxattr(p, key, *, refresh=False):
      if refresh or p not in attrs:
        attrs[p] = b"1" if posixpath.basename(p) in self.preserved else None
      return attrs[p]

    ns = dict(
      os=NS(
        path=NS(realpath=self.realpath, join=posixpath.join),
        stat=self.stat,
        listdir=lambda p: ["rlog.lock"] if posixpath.basename(p) in self.locked else ["rlog.zst"],
      ),
      time=NS(monotonic=lambda: 1.0),
      shutil=self.shutil,
      threading=NS(Event=object),
      AGNOS=not self.pc,
      Path=lambda p: NS(is_mount=lambda: p in self.mounts,
                        read_bytes=lambda: self.offroad, read_text=lambda **_: self.route),
      SEGMENT=SEGMENT,
      Paths=NS(log_root=lambda: self.root, log_root_external=lambda: ARCHIVE_ROOT),
      cloudlog=self.logger,
      RecordingOrder=lambda: NS(scan=lambda root, names, stop: names, unchanged=lambda root, name: True, skipped=0, undated={}),
      get_available_percent=self.available_percent,
      get_available_bytes=self.available_bytes,
      listdir_by_creation=lambda p: self.dirs[p],
      getxattr=getxattr,
    )
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
    return ns

  def run(self):
    waits = []
    event = NS(is_set=lambda: bool(waits), wait=lambda t: waits.append(t))
    ns = self.load()
    ns["deleter_thread"](event)
    return ns, waits


@pytest.mark.parametrize("path", [LOG_ROOT, LOG_ROOT + "/"])
def test_known_independent_mount_gets_two_percent(mocker, path):
  storage = Storage(mocker, archive=True)
  assert storage.load()["min_available_percent"](path) == 2


def test_unmounted_root_keeps_internal_reserve(mocker):
  storage = Storage(mocker, external=False)
  assert storage.load()["min_available_percent"](LOG_ROOT) == 10


def test_same_device_mount_keeps_internal_reserve(mocker):
  storage = Storage(mocker)
  storage.devices[LOG_ROOT] = 1
  assert storage.load()["min_available_percent"](LOG_ROOT) == 10


@pytest.mark.parametrize("root", ["/", "/data", "/tmp/logs", "/home/comma/logs"])
def test_unknown_roots_are_not_assumed_external(mocker, root):
  storage = Storage(mocker, root=root)
  assert storage.load()["min_available_percent"](root) == 10


def test_symlink_to_unknown_destination_is_conservative(mocker):
  storage = Storage(mocker)
  storage.aliases[LOG_ROOT] = "/somewhere/else"
  assert storage.load()["min_available_percent"](LOG_ROOT) == 10


def test_pc_keeps_original_policy(mocker):
  storage = Storage(mocker, pc=True)
  assert storage.load()["min_available_percent"](LOG_ROOT) == 10


@pytest.mark.parametrize("error", ["stat_error", "realpath_error"])
def test_detection_errors_keep_internal_policy(mocker, error):
  storage = Storage(mocker)
  setattr(storage, error, True)
  assert storage.load()["min_available_percent"](LOG_ROOT) == 10


@pytest.mark.parametrize("free", [10.0064, 7.0, 3.0, 2.0])
def test_external_above_or_at_two_percent_is_not_cleaned(mocker, free):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = free
  _, waits = storage.run()
  storage.shutil.rmtree.assert_not_called()
  assert waits == [30]
  assert storage.percent_calls[0] == ("internal", 3)


@pytest.mark.parametrize("free", [1.9999, 1.5, 0.0])
def test_external_below_two_percent_is_cleaned(mocker, free):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = free
  _, waits = storage.run()
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)
  assert waits == [0.1]


def test_five_gib_floor_remains_even_above_two_percent(mocker):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = 5.0
  storage.bytes[LOG_ROOT] = 5 * 1024**3 - 1
  ns, _ = storage.run()
  assert ns["MIN_BYTES"] == 5 * 1024**3
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)


def test_exactly_five_gib_is_not_below_floor(mocker):
  storage = Storage(mocker)
  storage.bytes[LOG_ROOT] = 5 * 1024**3
  storage.run()
  storage.shutil.rmtree.assert_not_called()


def test_one_inventory_per_reclaim_pass_and_no_restart_between_watermarks(mocker):
  storage = Storage(mocker)
  names = [OLD[:-1]+str(i) for i in range(6)]
  storage.dirs[LOG_ROOT] = names
  storage.percent[LOG_ROOT] = 1.99
  ns = storage.load()
  inventory = ns["listdir_by_creation"] = mocker.Mock(return_value=names)
  free = iter([2.0, 2.51, 2.999, 3.0])
  deleted = []

  def recover(path):
    deleted.append(posixpath.basename(path))
    storage.percent[LOG_ROOT] = next(free)

  waits = []
  def wait(seconds):
    waits.append(seconds)
    if seconds == 30:
      storage.percent[LOG_ROOT] = 2.6

  storage.shutil.rmtree.side_effect = recover
  ns["deleter_thread"](NS(is_set=lambda: len(waits) >= 6, wait=wait))
  assert waits == [0.1]*4 + [30, 30]
  assert deleted == names[:4]
  inventory.assert_called_once_with(LOG_ROOT)


@pytest.mark.parametrize("change", ["lock", "unmount", "different_device", "error", "exit"])
def test_recheck_between_deletions(mocker, change):
  storage = Storage(mocker)
  storage.locked.clear()
  storage.percent[LOG_ROOT] = 1.99
  waits = []

  def wait(seconds):
    waits.append(seconds)
    if change == "unmount":
      storage.mounts.clear()
    elif change == "different_device":
      storage.devices[LOG_ROOT] += 1
    elif change == "lock":
      storage.locked.add(CURRENT)
    elif change == "error":
      storage.vfs_error = True

  storage.load()["deleter_thread"](NS(is_set=lambda: len(waits) >= (1 if change == "exit" else 2), wait=wait))
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)


@pytest.mark.parametrize("distance", [0, 1, 2])
def test_new_bookmark_interrupts_batch_and_updates_preservation(mocker, distance):
  storage = Storage(mocker)
  names = [OLD[:-1]+str(i) for i in range(5)]
  storage.dirs[LOG_ROOT] = names
  storage.percent[LOG_ROOT] = 1.99
  ns = storage.load()
  waits = []

  def wait(seconds):
    waits.append(seconds)
    storage.preserved.add(names[1+distance])

  ns["deleter_thread"](NS(is_set=lambda: len(waits) == 2, wait=wait))
  assert waits == [.1, 10]
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + names[0])
  assert names[1] in ns["get_preserved_segments"](names)


def test_bookmarks_not_sacrificed_for_extra_headroom(mocker):
  storage = Storage(mocker)
  storage.locked.clear()
  storage.preserved.add(CURRENT)
  storage.percent[LOG_ROOT] = 1.99
  waits = []
  storage.shutil.rmtree.side_effect = lambda path: storage.percent.update({LOG_ROOT: 2.1})
  storage.load()["deleter_thread"](NS(is_set=lambda: len(waits) == 2, wait=waits.append))
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)


def test_refresh_only_reads_the_requested_attribute(mocker, tmp_path):
  first = str(tmp_path / OLD)
  second = str(tmp_path / CURRENT)
  read = mocker.patch.object(xattr_cache, "_getxattr", side_effect=[b"0", b"0", b"1"])
  assert xattr_cache.getxattr(first, "user.preserve") == b"0"
  assert xattr_cache.getxattr(second, "user.preserve") == b"0"
  assert xattr_cache.getxattr(first, "user.preserve", refresh=True) == b"1"
  assert xattr_cache.getxattr(first, "user.preserve") == b"1"
  assert xattr_cache.getxattr(second, "user.preserve") == b"0"
  assert read.call_count == 3


@pytest.mark.parametrize("flag,route,expected", [
  (b"1", "", ""), (b"0", "00000001--0123456789", "00000001--0123456789--"),
  (b"0", "", None), (b"0", "../", None), (b"1\n", "", None), (b"", "", None),
])
def test_indexing_scope(mocker, flag, route, expected):
  storage = Storage(mocker)
  storage.offroad, storage.route = flag, route
  assert storage.load()["indexing_scope"]() == expected


def test_warm_after_stable_standby_then_restrict_to_current_drive(mocker):
  storage = Storage(mocker)
  storage.offroad = b"1"
  ns = storage.load()
  now = 0
  warmed = []

  def wait(seconds):
    nonlocal now
    now += seconds
    if now == 15:
      storage.offroad, storage.route = b"0", "00000002--fedcba9876"

  ns["time"].monotonic = lambda: now
  ns["warm_index"] = lambda root, order, scope, device, stop: warmed.append((now, scope)) or True
  ns["deleter_thread"](NS(is_set=lambda: now >= 55, wait=wait))
  assert warmed == [(5, ""), (20, "00000002--fedcba9876--"), (50, "00000002--fedcba9876--")]
  storage.shutil.rmtree.assert_not_called()


@pytest.mark.parametrize("failure", [None, FileNotFoundError(), subprocess.TimeoutExpired("ionice", 1)])
def test_priority_affects_only_deleter_and_cannot_prevent_startup(mocker, failure):
  mocker.patch.object(deleter, "min_available_percent", return_value=2)
  mocker.patch.object(os, "getpriority", return_value=0)
  cpu = mocker.patch.object(os, "setpriority", side_effect=PermissionError if failure else None)
  io = mocker.patch.object(subprocess, "run", side_effect=failure)
  thread = mocker.patch.object(deleter, "deleter_thread")
  deleter.main()
  cpu.assert_called_once_with(os.PRIO_PROCESS, 0, 10)
  io.assert_called_once_with(["ionice", "-c", "2", "-n", "7", "-p", str(os.getpid())], check=True, timeout=1)
  thread.assert_called_once()


def test_active_lock_is_still_protected(mocker):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = 1.0
  storage.locked = {OLD, CURRENT}
  storage.run()
  storage.shutil.rmtree.assert_not_called()


def test_preserved_segment_still_has_lower_deletion_priority(mocker):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = 1.0
  storage.preserved = {OLD}
  storage.locked = set()
  storage.run()
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + CURRENT)


def test_space_read_failure_does_not_trigger_delete(mocker):
  storage = Storage(mocker)
  storage.vfs_error = True
  storage.run()
  storage.shutil.rmtree.assert_not_called()


@pytest.mark.parametrize("change", ["unmount", "space", "replaced", "lock", "preserve_error"])
def test_card_revalidated_after_indexing(mocker, change):
  storage = Storage(mocker)
  storage.percent[LOG_ROOT] = 1.0
  ns = storage.load()

  def scan(root, names, stop):
    if change == "unmount":
      storage.mounts.clear()
    elif change == "space":
      storage.percent[root] = 3.0
    elif change == "lock":
      storage.locked.add(OLD)
    elif change == "preserve_error":
      ns["getxattr"] = mocker.Mock(side_effect=OSError)
    return [OLD]

  ns["RecordingOrder"] = lambda: NS(scan=scan, unchanged=lambda *_: change != "replaced", skipped=0, undated={})
  waits = []
  ns["deleter_thread"](NS(is_set=lambda: bool(waits), wait=waits.append))
  storage.shutil.rmtree.assert_not_called()
  storage.shutil.move.assert_not_called()
  assert waits == [10]


@pytest.mark.parametrize("free", [11.0, 10.0, 9.9999, 3.0])
def test_internal_behavior_matches_original(mocker, free):
  actual = Storage(mocker, external=False)
  actual.percent[LOG_ROOT] = free
  _, waits = actual.run()
  if free < 10:
    actual.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)
    assert waits == [0.1]
  else:
    actual.shutil.rmtree.assert_not_called()
    assert waits == [30]


def test_unmounted_external_falls_back_to_ten_percent(mocker):
  storage = Storage(mocker)
  storage.mounts.clear()
  storage.devices[LOG_ROOT] = 1
  storage.percent[LOG_ROOT] = 9.0
  storage.run()
  storage.shutil.rmtree.assert_called_once_with(LOG_ROOT + "/" + OLD)


@pytest.mark.parametrize("archive_free,deleted", [(11.0, False), (10.0, False), (9.9999, True), (3.0, True)])
def test_native_archive_keeps_original_policy(mocker, archive_free, deleted):
  storage = Storage(mocker, external=False, archive=True)
  storage.percent[LOG_ROOT] = 9.0
  storage.percent[ARCHIVE_ROOT] = archive_free
  storage.run()
  assert storage.shutil.rmtree.called == deleted
  storage.shutil.move.assert_called_once_with(LOG_ROOT + "/" + OLD, ARCHIVE_ROOT + "/" + OLD)


def test_archive_on_data_filesystem_keeps_ten_percent(mocker):
  storage = Storage(mocker, external=False, archive=True)
  storage.devices[ARCHIVE_ROOT] = 1
  storage.percent[LOG_ROOT] = 9.0
  storage.percent[ARCHIVE_ROOT] = 9.0
  storage.run()
  storage.shutil.rmtree.assert_called_once_with(ARCHIVE_ROOT + "/" + OLD)


def load_config(agnos, log_root, system_free=12, recording_free=1.5):
  path = ROOT / "system/loggerd/config.py"
  nodes = [n for n in ast.parse(path.read_text()).body if not isinstance(n, (ast.Import, ast.ImportFrom))]

  def statvfs(path):
    free = system_free if path == "/data" else recording_free
    return NS(f_bavail=int(free * 100), f_blocks=10000, f_frsize=4096)

  ns = dict(AGNOS=agnos, os=NS(statvfs=statvfs), Paths=NS(log_root=lambda: log_root, log_root_external=lambda: ARCHIVE_ROOT))
  exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
  return ns


def test_agnos_tracks_system_and_recordings_separately():
  config = load_config(True, LOG_ROOT)
  available = config["get_available_percent"]
  assert available(100.0, path_type="system") == 12
  assert available(100.0) == 1.5
  assert available(100.0, path_type="external") == 1.5


def test_non_agnos_system_measurement_uses_original_log_path():
  config = load_config(False, "/home/user/logs")
  assert config["get_available_percent"](100.0, path_type="system") == 1.5


@pytest.mark.parametrize("system_free", [1.9, 2, 6.9, 7, 10])
@pytest.mark.parametrize("recording_free", [1.9, 2, 20])
def test_hardwared_publishes_internal_free_space_without_changing_startup_gate(system_free, recording_free):
  config = load_config(True, LOG_ROOT, system_free, recording_free)
  path = ROOT / "system/hardware/hardwared.py"
  thread = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == "hardware_thread")
  nodes = [n for n in ast.walk(thread) if isinstance(n, ast.Assign)]
  publish = next(n for n in nodes if ast.unparse(n.targets[0]) == "msg.deviceState.freeSpacePercent" and isinstance(n.value, ast.Call))
  gate = next(n for n in nodes if ast.unparse(n.targets[0]) == "startup_conditions['free_space']")
  state = NS()
  ns = dict(get_available_percent=config["get_available_percent"], msg=NS(deviceState=state), startup_conditions={})
  exec(compile(ast.Module(body=[publish, gate], type_ignores=[]), str(path), "exec"), ns)
  assert state.freeSpacePercent == system_free
  assert ns["startup_conditions"]["free_space"] == (system_free > 2)
