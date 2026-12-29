from threading import Event
import os

import pytest
import zstandard

from openpilot.cereal import log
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


def test_unverified_cold_start_can_only_use_same_route(tmp_path):
  a = OLD.rsplit("--", 1)[0] + "--0"
  segment(tmp_path, a, 30*NS)
  segment(tmp_path, NEW, 10*NS, EPOCH+30*NS)
  order = RecordingOrder(None)
  assert order.scan(tmp_path, [a, NEW]) == [NEW]
  segment(tmp_path, OLD, 90*NS, EPOCH+60*NS)
  assert order.scan(tmp_path, [a, NEW, OLD]) == [a, NEW, OLD]
  segment(tmp_path, a, 30*NS, EPOCH-999*NS)
  assert order.scan(tmp_path, [a, NEW, OLD]) == [NEW]


def test_unknown_inconsistent_damaged_or_locked(tmp_path):
  qlog = segment(tmp_path, NEW, NS, EPOCH, other=EPOCH+6*NS)
  (tmp_path / "lost+found").mkdir()
  segment(tmp_path, OLD, NS, EPOCH)
  lock = tmp_path / OLD / "rlog.lock"
  lock.touch()
  order = RecordingOrder(None)
  names = [NEW, OLD, "lost+found", "boot", "crash"]
  assert order.scan(tmp_path, names) == []
  qlog.write_bytes(b"not a zstd log")
  lock.unlink()
  assert order.scan(tmp_path, names) == [OLD]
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
