from threading import Event
import os

import pytest
import zstandard

from openpilot.cereal import log
from openpilot.system.loggerd import deleter
from openpilot.system.loggerd import recording_order
from openpilot.system.loggerd.recording_order import RecordingOrder
from openpilot.system.loggerd.recording_time import NS, read_timing

EPOCH = 1_797_000_000 * NS
OLD = "ffffffff--aaaaaabbbb--20"
NEW = "00000001--0000000001--0"


def segment(root, name, start, utc=None, *, gps=False, other=None, idx="narrowRoadEncodeIdx"):
  path = root / name
  path.mkdir(exist_ok=True)
  entries = []

  def event(ts, **fields):
    entries.append(log.Event.new_message(logMonoTime=ts, **fields).to_bytes())

  event(3*NS, initData={"wallTimeNanos": EPOCH})
  event(start, sentinel={"type": "startOfSegment"})
  event(start, valid=False, clocks={"wallTimeNanos": EPOCH+20000*NS})
  event(start, gpsLocation={"hasFix": False, "unixTimestampMillis": EPOCH//1_000_000})
  for i in (0, 2, 1):
    t = start+i*50_000_000
    event(start+NS, **{idx: {"timestampSof": t, "segmentId": i}})
  if utc:
    if gps:
      event(start+NS, gpsLocation={"hasFix": True, "unixTimestampMillis": (utc+NS)//1_000_000})
    else:
      event(start+NS, clocks={"wallTimeNanos": utc+NS})
  if other:
    event(start+NS, clocks={"wallTimeNanos": other+NS})
  qlog = path / "qlog.zst"
  # The on-device streaming writer doesn't advertise the decompressed size.
  qlog.write_bytes(zstandard.ZstdCompressor(write_content_size=False).compress(b"".join(entries)))
  return qlog


def test_age_not_derived_from_name_or_filesystem_dates(tmp_path):
  late = segment(tmp_path, NEW, 30*NS, EPOCH+3600*NS)
  early = segment(tmp_path, OLD, 600*NS, EPOCH, gps=True)
  os.utime(late, (1, 1))
  os.utime(early, (20, 20))
  order = RecordingOrder(tmp_path / "cache.json")
  assert order.scan(tmp_path, [NEW, OLD]) == [OLD, NEW]
  assert order.unchanged(tmp_path, OLD)
  assert order.skipped == 0


def test_interrupted_standby_index_resumes_without_publishing_a_partial_order(tmp_path, monkeypatch):
  cache = tmp_path / "cache.json"
  segment(tmp_path, NEW, NS, EPOCH+NS)
  segment(tmp_path, OLD, NS, EPOCH)
  scope = ""
  reads = []

  def read(path):
    nonlocal scope
    reads.append(path.parent.name)
    scope = NEW.rpartition("--")[0] + "--"
    return read_timing(path)

  monkeypatch.setattr(recording_order, "read_timing", read)
  monkeypatch.setattr(deleter, "indexing_scope", lambda: scope)
  monkeypatch.setattr(deleter, "min_available_percent", lambda root: 2)
  order = RecordingOrder(cache)
  assert not deleter.warm_index(tmp_path, order, "", tmp_path.stat().st_dev, Event())
  assert len(reads) == 1 and not order.times and not order.undated
  restarted = RecordingOrder(cache)
  assert list(restarted.rows) == reads
  assert restarted.scan(tmp_path, [NEW, OLD]) == [OLD, NEW]
  assert sorted(reads) == [NEW, OLD]


def test_driving_indexes_only_current_closed_and_changed_segments(tmp_path, mocker, monkeypatch):
  scope = NEW.rpartition("--")[0] + "--"
  active = scope+"1"
  segment(tmp_path, OLD, NS, EPOCH)
  segment(tmp_path, NEW, NS, EPOCH+NS)
  segment(tmp_path, active, 61*NS, EPOCH+61*NS)
  lock = tmp_path / active / "rlog.lock"
  lock.touch()
  order = RecordingOrder(tmp_path / "cache.json")
  assert order.warm(tmp_path, [OLD], Event(), lambda: True)
  reads = mocker.spy(recording_order, "read_timing")
  stats = mocker.spy(recording_order, "fingerprint")
  monkeypatch.setattr(deleter, "indexing_scope", lambda: scope)
  monkeypatch.setattr(deleter, "min_available_percent", lambda root: 2)
  def tick():
    assert deleter.warm_index(tmp_path, order, scope, tmp_path.stat().st_dev, Event())

  tick()
  tick()
  assert set(order.rows) == {NEW, OLD}
  reads.assert_called_once_with(tmp_path / NEW / "qlog.zst")
  lock.unlink()
  tick()
  assert reads.call_count == 2
  segment(tmp_path, NEW, NS, EPOCH+NS)
  os.utime(tmp_path / NEW / "qlog.zst", (1, 1))
  tick()
  assert reads.call_count == 3
  assert not any(call.args[1] == OLD for call in stats.call_args_list)
  assert order.scan(tmp_path, [OLD, NEW, active]) == [OLD, NEW, active]
  assert reads.call_count == 3


def test_unverified_cold_start_can_only_use_same_route(tmp_path):
  a = OLD.rsplit("--", 1)[0] + "--0"
  segment(tmp_path, a, 30*NS)
  segment(tmp_path, NEW, 10*NS, EPOCH+30*NS)
  order = RecordingOrder(None)
  assert order.scan(tmp_path, [a, NEW]) == [NEW]
  assert set(order.undated) == {a}
  segment(tmp_path, OLD, 90*NS, EPOCH+60*NS)
  assert order.scan(tmp_path, [a, NEW, OLD]) == [a, NEW, OLD]
  assert not order.undated
  segment(tmp_path, a, 30*NS, EPOCH-999*NS)
  assert order.scan(tmp_path, [a, NEW, OLD]) == [NEW]
  assert set(order.undated) == {a, OLD}


def test_unknown_inconsistent_damaged_or_locked(tmp_path):
  qlog = segment(tmp_path, NEW, NS, EPOCH, other=EPOCH+6*NS)
  (tmp_path / "lost+found").mkdir()
  segment(tmp_path, OLD, NS, EPOCH)
  lock = tmp_path / OLD / "rlog.lock"
  lock.touch()
  order = RecordingOrder(None)
  names = [NEW, OLD, "lost+found", "boot", "crash"]
  assert order.scan(tmp_path, names) == []
  assert set(order.undated) == {NEW}
  assert order.unchanged(tmp_path, NEW)
  qlog.write_bytes(b"not a zstd log")
  assert not order.unchanged(tmp_path, NEW)
  lock.unlink()
  assert order.scan(tmp_path, names) == [OLD]
  assert not order.undated
  lock.touch()
  assert not order.unchanged(tmp_path, OLD)


@pytest.mark.parametrize("idx", ["narrowRoadEncodeIdx", "wideRoadEncodeIdx", "cabinEncodeIdx", "qNarrowRoadEncodeIdx"])
def test_uses_earliest_frame(tmp_path, idx):
  qlog = segment(tmp_path, NEW, NS, EPOCH, idx=idx)
  t = read_timing(qlog)
  assert t.first == NS
  assert t.first + t.offset == EPOCH


def test_complete_packets_in_unfinished_zstd_frame_not_eligible(tmp_path):
  qlog = segment(tmp_path, OLD, NS, EPOCH)
  data = zstandard.ZstdDecompressor().decompress(qlog.read_bytes(), max_output_size=100000)
  writer = zstandard.ZstdCompressor().compressobj()
  qlog.write_bytes(writer.compress(data) + writer.flush(zstandard.COMPRESSOBJ_FLUSH_BLOCK))
  order = RecordingOrder(None)
  assert order.scan(tmp_path, [OLD]) == []
  assert not order.undated
  qlog.write_bytes(qlog.read_bytes() + writer.flush())
  assert order.scan(tmp_path, [OLD]) == [OLD]


def test_cache_restart_replacement_and_shutdown(tmp_path, monkeypatch):
  cache = tmp_path / "cache.json"
  cache.write_text("broken")
  segment(tmp_path, OLD, NS, EPOCH)
  segment(tmp_path, NEW, NS, EPOCH+NS)
  names = [NEW, OLD]
  assert RecordingOrder(cache).scan(tmp_path, names) == [OLD, NEW]
  with monkeypatch.context() as m:
    m.setattr("openpilot.system.loggerd.recording_order.read_timing", lambda p: pytest.fail("not cached"))
    assert RecordingOrder(cache).scan(tmp_path, names) == [OLD, NEW]
  segment(tmp_path, NEW, 2*NS, EPOCH-NS, gps=True)
  assert RecordingOrder(cache).scan(tmp_path, names) == [NEW, OLD]
  stop = Event()
  stop.set()
  assert RecordingOrder(None).scan(tmp_path, names, stop) == []


@pytest.fixture
def caches(tmp_path, monkeypatch):
  current = tmp_path.resolve() / "sunnypilot-recording" / recording_order.CACHE.name
  legacy = tmp_path.resolve() / "media/0" / current.name
  current.parent.mkdir(mode=0o700)
  legacy.parent.mkdir(parents=True)
  monkeypatch.setattr(recording_order, "CACHE", current)
  monkeypatch.setattr(recording_order, "LEGACY_CACHE", legacy)
  return current, legacy


def test_migrate_legacy_index_and_reuse_after_restart(tmp_path, caches, monkeypatch):
  current, legacy = caches
  segment(tmp_path, OLD, NS, EPOCH)
  segment(tmp_path, NEW, NS, EPOCH+NS)
  names = [NEW, OLD]
  assert RecordingOrder(legacy).scan(tmp_path, names) == [OLD, NEW]
  original = legacy.read_bytes()
  with monkeypatch.context() as m:
    m.setattr(recording_order, "read_timing", lambda p: pytest.fail("unexpected qlog read"))
    assert RecordingOrder(current, readonly=True).scan(tmp_path, names) == [OLD, NEW]
    assert not current.exists()
    assert RecordingOrder(current).scan(tmp_path, names) == [OLD, NEW]
    assert current.read_bytes() == original and legacy.read_bytes() == original
    assert current.stat().st_mode & 0o777 == 0o600
    legacy.unlink()
    assert RecordingOrder(current).scan(tmp_path, names) == [OLD, NEW]
  segment(tmp_path, NEW, NS, EPOCH-NS)
  assert RecordingOrder(current).scan(tmp_path, names) == [NEW, OLD]


@pytest.mark.parametrize("case", ["missing", "mode", "symlink", "rename_failure", "changed_dir"])
def test_private_cache_failure_does_not_disable_ordering(tmp_path, caches, monkeypatch, case):
  current, legacy = caches
  segment(tmp_path, OLD, NS, EPOCH)
  segment(tmp_path, NEW, NS, EPOCH+NS)
  if case in ("missing", "symlink"):
    current.parent.rmdir()
    if case == "symlink":
      current.parent.symlink_to(legacy.parent)
  elif case == "mode":
    current.parent.chmod(0o755)
  elif case == "rename_failure":
    def fail(*args):
      raise PermissionError("read-only")
    monkeypatch.setattr(recording_order.os, "replace", fail)
  order = RecordingOrder(current)
  if case == "changed_dir":
    current.parent.rmdir()
    current.parent.symlink_to(legacy.parent)
  assert order.scan(tmp_path, [NEW, OLD]) == [OLD, NEW]
  assert order.unchanged(tmp_path, OLD)
  assert not list(current.parent.glob("*")) and not legacy.exists()


def test_invalid_index_rebuilt_without_following_links(tmp_path, caches):
  current, legacy = caches
  original = tmp_path / "other"
  original.write_bytes(b"not a cache")
  current.symlink_to(original)
  legacy.write_text("broken")
  segment(tmp_path, OLD, NS, EPOCH)
  assert RecordingOrder(current).scan(tmp_path, [OLD]) == [OLD]
  assert not current.is_symlink() and original.read_bytes() == b"not a cache"
  assert legacy.read_text() == "broken"


def test_readonly_preview_and_card_read_failure(tmp_path, monkeypatch):
  cache = tmp_path / "cache.json"
  segment(tmp_path, NEW, NS, EPOCH+NS)
  segment(tmp_path, OLD, NS, EPOCH)
  order = RecordingOrder(cache, readonly=True)
  assert order.scan(tmp_path, [NEW, OLD]) == [OLD, NEW]
  assert not cache.exists()

  def fail(path):
    if path.parent.name == OLD:
      raise OSError("card read error")
    return read_timing(path)

  monkeypatch.setattr("openpilot.system.loggerd.recording_order.read_timing", fail)
  assert RecordingOrder(None).scan(tmp_path, [NEW, OLD]) == []


def test_no_symlinks(tmp_path):
  qlog = segment(tmp_path, OLD, NS, EPOCH)
  alias = tmp_path / NEW
  alias.symlink_to(qlog.parent)
  assert RecordingOrder(None).scan(tmp_path, [NEW]) == []
  alias.unlink()
  alias.mkdir()
  (alias / "qlog.zst").symlink_to(qlog)
  assert RecordingOrder(None).scan(tmp_path, [NEW]) == []


@pytest.mark.parametrize("preserve,lock,expected", [(False, False, OLD), (True, False, NEW), (False, True, NEW)])
def test_real_selector_with_mocked_deletion(tmp_path, mocker, preserve, lock, expected):
  from openpilot.system.loggerd.tests.test_external_retention import Storage
  segment(tmp_path, NEW, NS, EPOCH+3600*NS)
  segment(tmp_path, OLD, NS, EPOCH)
  storage = Storage(mocker, root=str(tmp_path))
  storage.dirs[str(tmp_path)] = [NEW, OLD]
  storage.percent[str(tmp_path)] = 1.9
  storage.preserved = {OLD} if preserve else set()
  storage.locked = {OLD} if lock else set()
  funcs = storage.load()
  funcs["min_available_percent"] = lambda root: 2
  funcs["RecordingOrder"] = lambda: RecordingOrder(None)
  assert funcs["deleter_step"]() == (True, str(tmp_path / expected))
  storage.shutil.rmtree.assert_called_once_with(str(tmp_path / expected))


@pytest.mark.parametrize("case,expected", [
  ("mixed", NEW), ("only_unknown", NEW), ("conflict", NEW), ("at_threshold", None),
  ("locked", OLD), ("preserved", OLD), ("io_error", None), ("replaced", None),
])
def test_undated_external_pressure(tmp_path, mocker, monkeypatch, case, expected):
  from openpilot.system.loggerd.tests.test_external_retention import Storage
  root = str(tmp_path)
  storage = Storage(mocker, root=root)
  storage.percent[root] = 2.0 if case == "at_threshold" else 1.99
  storage.dirs[root] = [NEW]
  if case not in ("only_unknown", "replaced"):
    segment(tmp_path, OLD, NS, EPOCH)
    storage.dirs[root].insert(1 if case == "io_error" else 0, OLD)
  conflict = case in ("conflict", "io_error")
  qlog = segment(tmp_path, NEW, NS, EPOCH if conflict else None, other=EPOCH+6*NS if conflict else None)
  if case == "locked":
    storage.locked.add(NEW)
  if case == "preserved":
    storage.preserved.add(NEW)
  if case == "io_error":
    def read(path):
      if path.parent.name == OLD:
        raise OSError("card failure after an undated segment")
      return read_timing(path)
    monkeypatch.setattr("openpilot.system.loggerd.recording_order.read_timing", read)
  funcs = storage.load()
  funcs["min_available_percent"] = lambda root: 2
  funcs["RecordingOrder"] = lambda: RecordingOrder(None)
  if case == "replaced":
    def replace(*args):
      qlog.write_bytes(b"replacement")
    funcs["getxattr"] = replace
  _, removed = funcs["deleter_step"]()
  if expected:
    assert removed == str(tmp_path / expected)
    storage.shutil.rmtree.assert_called_once_with(removed)
  else:
    assert removed is None
    storage.shutil.rmtree.assert_not_called()


def test_thread_stops_after_one_undated_segment_recovers_space(tmp_path, mocker):
  from openpilot.system.loggerd.tests.test_external_retention import Storage
  root = str(tmp_path)
  storage = Storage(mocker, root=root)
  extra = NEW.rsplit("--", 1)[0] + "--1"
  segment(tmp_path, OLD, NS, EPOCH)
  segment(tmp_path, NEW, NS)
  segment(tmp_path, extra, 61*NS)
  storage.dirs[root] = [OLD, NEW, extra]
  storage.percent[root] = 1.99
  funcs = storage.load()
  funcs["min_available_percent"] = lambda root: 2
  funcs["RecordingOrder"] = lambda: RecordingOrder(None)
  stop = Event()
  waits = []

  def recover(path):
    storage.dirs[root].remove(os.path.basename(path))
    storage.percent[root] = 3.0

  def wait(seconds):
    waits.append(seconds)
    if seconds == 30 or len(waits) > 3:
      stop.set()

  storage.shutil.rmtree.side_effect = recover
  mocker.patch.object(stop, "wait", side_effect=wait)
  funcs["deleter_thread"](stop)
  storage.shutil.rmtree.assert_called_once_with(str(tmp_path / NEW))
  assert waits == [0.1, 30]
  assert storage.dirs[root] == [OLD, extra]
