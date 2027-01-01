"""Synthetic PQ Diagnose_1 frames in real rlog/qlog containers. No live CAN."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zstandard as zstd

from openpilot.cereal import log
from openpilot.system.qcomgpsd import sharan_clock as clock

SHARAN = "VOLKSWAGEN_SHARAN_MK2"
BASE = 1798732796  # 2026-12-31 23:59:56 Taiwan time
TW = 8 * 3600


def car(name=SHARAN):
  e = log.Event.new_message(logMonoTime=9_000_000_000)
  e.init("carParams").carFingerprint = name
  return e.to_bytes()


def can(t, src=0, offset=TW, *, address=2000, kind="can", valid=True, day=None, old=False):
  e = log.Event.new_message(logMonoTime=(10+t)*10**9, valid=valid)
  frame = e.init(kind, 1)[0]
  frame.src, frame.address = src, address
  d = dt.datetime.fromtimestamp(BASE+t+offset, dt.UTC)
  y, m, day = day or (d.year, d.month, d.day)
  bits = (y-2000)<<28 | m<<35 | day<<39 | d.hour<<44 | d.minute<<49 | d.second<<55 | int(old)<<63
  frame.dat = bits.to_bytes(8, "little")
  return e.to_bytes()


def gps(t, *, valid=True, fix=True, source="qcomdiag", stamp=None):
  e = log.Event.new_message(logMonoTime=(10+t)*10**9, valid=valid)
  g = e.init("gpsLocation")
  g.source, g.hasFix = source, fix
  g.unixTimestampMillis = (BASE+(t if stamp is None else stamp))*1000
  return e.to_bytes()


class TestSharanClock(unittest.TestCase):
  def setUp(self):
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.parked = self.enterContext(patch.object(clock, "is_offroad", return_value=True))

  def write(self, events, number=1, segment=0):
    folder = self.root / f"{number:08x}--a1b2c3d4e5--{segment}"
    folder.mkdir(exist_ok=True)
    path = folder / ("qlog.zst" if segment else "rlog.zst")
    path.write_bytes(zstd.ZstdCompressor().compress(b"".join(events)))

  def test_decode_leap_day_ignores_odometer_but_rejects_old_time(self):
    # Independent byte fixture with bit 62 (old mileage) set, bit 63 clear.
    raw = bytes.fromhex("ffdebc8a913edd5a")
    self.assertEqual(clock.fields(raw), ((2024, 2, 29), 19*3600 + 46*60 + 53))
    for bad in (raw[:-1], raw+b"x", raw[:-1]+b"\xda"):
      with self.subTest(bad=bad), self.assertRaises(ValueError):
        clock.fields(bad)
    for bad in (bytes(8), bytes.fromhex("ffdebc7a913edd5a")):
      self.assertIn("日期錯=1", clock.bus_report(0, [(1, clock.fields(bad))], []))

  def test_impossible_month_with_a_running_clock_across_midnight(self):
    self.write([car(), can(0, old=True)] + [p for t in range(12) for p in (can(t, offset=TW-6, day=(2099, 14, 21)), gps(t))])
    out = clock.report(self.root)
    self.assertIn("格式有效/收到=0/13 舊或長度錯=1 首日欄=2099-14-21 日期錯=12 時分秒錯=0", out)
    self.assertIn("首完整=? 第5秒值=? 無完整時間 僅時分秒 台灣日內差=-6.00s", out)
    self.assertNotIn("台灣相符", out)

  def test_invalid_hms_and_empty_or_stale_fields_are_not_clock_samples(self):
    rows = [(i, clock.fields((63<<55).to_bytes(8, "little"))) for i in range(6)]
    report = clock.bus_report(1, rows + [(7, None)], [])
    self.assertIn("日期錯=6 時分秒錯=6", report)
    self.assertIn("無完整時間", report)
    self.assertNotIn("日內差", report)

  def test_comparison_with_assistance_log_and_first_gnss(self):
    start = log.Event.new_message(logMonoTime=11_000_000_000, logMessage="EG25 XTRA: prestart summary")
    first = log.Event.new_message(logMonoTime=12_000_000_000)
    first.init("qcomGnss")
    self.write([car(), start.to_bytes(), first.to_bytes()] + [p for t in range(8) for p in (can(t), gps(t))])
    report = clock.report(self.root)
    self.assertIn("輔助首誌=11.00 首GNSS=12.00", report)
    self.assertIn("首見=10.00 首完整=10.00 第5秒值=14.00", report)

  def test_buses_and_offsets_remain_separate_across_midnight(self):
    self.write([car()] + [p for t in range(8) for p in (can(t), can(t, 1, 0), can(t, 2, TW+180), gps(t))])
    out = clock.report(self.root)
    for bus, label in enumerate(("台灣相符", "UTC相符", "偏差")):
      self.assertRegex(out, rf"bus={bus} .*8/8 .*{label}")
    self.assertNotIn("a1b2c3d4e5", out)

  def test_only_received_physical_frames_on_this_platform(self):
    self.write([car()] + [p for t in range(8) for p in (can(t, 128), can(t, 192), can(t, 3), can(t, address=1999),
                                                        can(t, kind="sendcan"), can(t, valid=False), gps(t))])
    self.assertIn("未見 0x7D0", clock.report(self.root))
    self.write([car("VOLKSWAGEN_GOLF_MK7")] + [p for t in range(8) for p in (can(t), gps(t))])
    self.assertIn("非Sharan", clock.report(self.root))

  def test_clock_jump_is_not_an_offset(self):
    self.write([car()] + [p for t in range(8) for p in (can(t, offset=TW if t < 4 else TW+3600), gps(t))])
    self.assertIn("不連續", clock.report(self.root))

  def test_duplicate_can_reports_do_not_meet_the_five_second_threshold(self):
    self.write([car()] + [p for t in range(8) for p in (can(t, offset=TW-t%2), gps(t))])
    self.assertIn("不連續", clock.report(self.root))

  def test_only_distinct_valid_native_fixes_and_same_route_fallback(self):
    for opts in ({"valid": False}, {"fix": False}, {"source": "car"}, {"stamp": 0}):
      with self.subTest(opts=opts):
        self.write([car()] + [p for t in range(8) for p in (can(t), gps(t, **opts))])
        self.assertIn("缺GPS", clock.report(self.root))
    self.write([car()] + [can(t) for t in range(8)])
    self.write([gps(t) for t in range(60, 68)], number=2, segment=1)
    self.assertIn("缺GPS", clock.report(self.root))
    self.write([gps(t) for t in range(60, 68)], segment=1)
    self.assertIn("台灣相符", clock.report(self.root))

  def test_latest_three_and_offroad_only(self):
    self.write([car("OTHER")])
    for n in range(2, 5):
      self.write([car()] + [p for t in range(8) for p in (can(t), gps(t))], number=n)
    out = clock.report(self.root)
    self.assertNotIn("非Sharan", out)
    self.assertEqual(out.count("台灣相符"), 3)
    self.parked.return_value = False
    self.assertIn("待機", clock.report(self.root))
