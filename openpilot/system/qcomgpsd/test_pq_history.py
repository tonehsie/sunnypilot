import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zstandard as zstd

from opendbc.car.structs import CarParams
from openpilot.cereal import log
from openpilot.system.qcomgpsd import fix_history, pq_clock as pq, pq_history as history, sharan_clock, time_floor as floor, xtra
from openpilot.system.qcomgpsd.test_pq_clock import A, B, C, frame


def event(t, kind, **fields):
  return log.Event.new_message(logMonoTime=round(t * 1e9), valid=True, **{kind: fields}).to_bytes()


class TestHistory(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name).resolve()
    for mod, name in ((floor, "SAVED"), (floor, "PROVISIONAL"), (floor, "RTC"), (xtra, "OFFROAD"), (xtra, "DISABLE")):
      self.enterContext(patch.object(mod, name, self.root / name))
    self.enterContext(patch.object(floor, "min_date", return_value=dt.datetime(2025, 1, 1)))
    xtra.OFFROAD.write_bytes(b"1")
    self.params = {"CarParamsPersistent": CarParams.new_message(carFingerprint=pq.SHARAN, carVin="test").to_bytes(),
                   "HardwareSerial": "serial"}
    self.rows = [{"boot": A, "start_s": "18.0", "diag_s": "22.0"}, {"boot": B, "start_s": "21.5", "diag_s": "1079.4"}]
    self.enterContext(patch.object(fix_history, "read_rows", return_value=self.rows))
    self.saved = (17625 + 3195) * pq.DAY + 4 * 3600 + 1200
    floor.save(self.saved)
    self.older = self.route(194, day=3194, correction=8.15, first=40.)
    self.newer = self.route(195)

  def route(self, index, day=3195, correction=7.89, first=1100.96, *, boot=None, both=True, gps=True, clock=0, closed=True):
    raw = day * pq.DAY + 12 * 3600
    zero = raw + 17625 * pq.DAY - pq.TAIPEI + correction
    boot = boot if boot is not None else index
    ids = [{"key": "HardwareSerial", "value": b"serial"}, {"key": "CurrentBootlog", "value": f"{boot:08x}--abcdef0123".encode()}]
    header = event(8, "initData", deviceType="tizi", params={"entries": ids})
    last = int((first - 8) // 60)
    for i in range(last + 1):
      path = self.root / f"{index:08x}--abcde12345--{i}"
      path.mkdir(exist_ok=True)
      data = [header, event(8+60*i, "sentinel", type="startOfSegment" if i else "startOfRoute")]
      if i == 0:
        base = path
        data.append(event(10, "carParams", carFingerprint=pq.SHARAN, carVin="test"))
        for t in range(12, 20):
          can = [{"address": pq.DIAGNOSE_1, "src": bus, "dat": frame(raw+t)} for bus in range(2 if both else 1)]
          data.append(log.Event.new_message(logMonoTime=t*10**9, valid=True, can=can).to_bytes())
      if i == last:
        for j in range(5):
          t = first+j
          data.append(event(t, "gpsLocation", hasFix=gps, source="qcomdiag", unixTimestampMillis=round((zero+t)*1000)))
          data.append(event(t, "clocks", wallTimeNanos=round((zero+t+clock)*1e9)))
      if closed or i < last:
        data.append(event(68+60*i, "sentinel", type="endOfRoute" if i == last else "endOfSegment"))
      blob = zstd.ZstdCompressor(write_content_size=False).compress(b"".join(data))
      (path / ("qlog.zst" if i else "rlog.zst")).write_bytes(blob)
    return base

  def run_history(self):
    return history.backfill(self.params, self.root)

  def test_recover_late_fix_from_qlog_18_and_use_only_next_boot(self):
    self.assertIn("台灣日內差=-7.89s", sharan_clock.route_report(self.newer)[1])
    self.assertIsNone(pq.load())
    model = self.run_history()
    self.assertTrue(model.qualified())
    self.assertEqual((model.epoch, model.adjust, model.boot), (17625, 7890, B))
    self.assertEqual(pq.load(), model)
    self.assertIsNone(self.run_history())
    raw = 3195 * pq.DAY + 12 * 3600 + 2400
    with patch.object(fix_history, "boot_tag", return_value=C):
      floor._write_record(pq.live_path(), f"{C}:17000:{raw*1000}".encode())
      self.assertAlmostEqual(pq.hint_offset(18, self.saved), self.saved + 1207.89)
      self.assertIsNone(pq.hint_offset(20, self.saved))
    self.assertEqual(floor.load(), self.saved)
    self.assertFalse(floor.PROVISIONAL.exists())

  def test_require_independent_concordant_days_and_complete_data(self):
    for change in ({"boot": 194}, {"day": 3194}, {"both": False}, {"gps": False}, {"clock": 10},
                   {"closed": False}, {"correction": 11}, {"correction": 65}):
      with self.subTest(change=change):
        self.route(195, **change)
        self.assertIsNone(self.run_history())
        self.assertIsNone(pq.load())

  def test_skip_ambiguous_local_mapping(self):
    self.rows.append(dict(self.rows[-1], boot=C))
    self.assertIsNone(self.run_history())
    self.rows[2]["boot"] = A
    self.rows[1]["boot"] = A
    self.assertIsNone(self.run_history())

  def test_skip_stale_checkpoints_and_changed_clocks(self):
    floor.save(self.saved+3*pq.DAY)
    self.assertIsNone(self.run_history())
    floor.save(self.saved)
    self.route(196, correction=75, first=1135)
    self.rows.append({"boot": C, "start_s": "35.0", "diag_s": "1100.0"})
    self.assertIsNone(self.run_history())
    self.assertIsNone(pq.load())

  def test_require_same_car_and_device(self):
    for key, value in (("HardwareSerial", "different"), ("CarParamsPersistent", b""),
                       ("CarParamsPersistent", CarParams.new_message(carFingerprint=pq.SHARAN, carVin="other").to_bytes()),
                       ("CarParamsPersistent", CarParams.new_message(carFingerprint="OTHER").to_bytes())):
      with patch.dict(self.params, {key: value}):
        self.assertIsNone(self.run_history())

  def test_reject_locked_redirected_or_incomplete_history(self):
    path = self.newer.with_name(self.newer.name[:-1]+"18")
    lock = path / "rlog.lock"
    lock.touch()
    self.assertIsNone(self.run_history())
    lock.unlink()
    qlog = path / "qlog.zst"
    real = qlog.rename(path / "real.zst")
    qlog.symlink_to(real)
    self.assertIsNone(self.run_history())
    qlog.unlink()
    qlog.write_bytes(real.read_bytes()[:-5])
    self.assertIsNone(self.run_history())

  def test_discard_in_progress_on_transition_or_conflicting_newer_model(self):
    def leave(*args):
      xtra.OFFROAD.write_bytes(b"0")
      return None
    with patch.object(history, "sample", side_effect=leave):
      with self.assertRaises(history.NotParked):
        self.run_history()
    self.assertIsNone(pq.load())
    xtra.OFFROAD.write_bytes(b"1")
    newer = pq.Model(17625, 7890, 0, self.saved, C)
    self.assertTrue(pq.store(newer, expected=None))
    self.assertIsNone(self.run_history())
    self.assertFalse(pq.store(None, expected=None))
    self.assertEqual(pq.load(), newer)

  def test_only_once_after_continuous_standby_stop_on_transition(self):
    job = pq.HistoryJob()
    with patch.object(pq.time, "monotonic") as now, patch.object(pq.subprocess, "Popen") as spawn:
      for t, parked in [(30, True), (59, True), (60, False), (65, True), (84, True)]:
        now.return_value = t
        job.tick(parked, self.params)
        spawn.assert_not_called()
      now.return_value = 85
      job.tick(True, self.params)
      child = spawn.return_value
      child.poll.return_value = None
      job.tick(False, self.params)
      child.kill.assert_called_once()
      child.poll.return_value = 0
      job.tick(True, self.params)
      now.return_value = 200
      job.tick(True, self.params)
      spawn.assert_called_once()
      self.assertTrue(job.done)
      self.assertIsNone(job.child)
