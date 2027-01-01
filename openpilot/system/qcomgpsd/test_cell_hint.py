"""Receiver-only time hints: parse carrier replies and recognize a reset RTC."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpilot.system.qcomgpsd import time_floor as f
from openpilot.system.qcomgpsd.xtra import parse_qlts

UTC = int(dt.datetime(2027, 1, 1, 3, 41, 22, tzinfo=dt.UTC).timestamp())
STAMP = "2027/01/01,03:41:22"


class TestCarrierReply(unittest.TestCase):
  def test_gmt_is_not_adjusted_by_zone_or_daylight_saving(self):
    for zone, dst in (("+32", "0"), ("-48", "1"), ("+48", "2"), ("+00", "0")):
      for reply in (f'+QLTS: "{STAMP}{zone},{dst}"', f'+QLTS:"{STAMP}{zone}",{dst}'):
        with self.subTest(reply=reply):
          self.assertEqual(parse_qlts(["AT+QLTS=1", reply, "+CEREG: 1"]), (UTC, zone, dst))

  def test_missing_empty_duplicate_or_conflicting(self):
    good = f'+QLTS: "{STAMP}+32,0"'
    for lines in ([], ["OK"], ['+QLTS: ""'], [good, good], [good, '+QLTS: ""'], [good, good.replace("+32", "+00")]):
      with self.subTest(lines=lines):
        self.assertIsNone(parse_qlts(lines))

  def test_invalid_calendar_and_out_of_range_dates(self):
    for stamp in ("1980/01/06,00:00:00", "2035/01/01,00:00:00", "2027/02/29,03:41:22", "2027/01/01,24:00:00",
                  "27/01/01,03:41:22", "2027/01/01,03:41:60"):
      with self.subTest(stamp=stamp):
        self.assertIsNone(parse_qlts([f'+QLTS: "{stamp}+32,0"']))

  def test_bad_suffixes_and_truncated_lines(self):
    for suffix in ('+49,0"', '-49",1', '32,0"', '+32"', '+32,3"', '+32",3', '+32,0', '+32,0",1', '+32,0" junk'):
      with self.subTest(suffix=suffix):
        self.assertIsNone(parse_qlts([f'+QLTS: "{STAMP}{suffix}']))


class TestResetFloor(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    for name in ("SAVED", "RTC", "PROVISIONAL"):
      self.enterContext(patch.object(f, name, Path(tmp.name) / name))
    self.anchor = f.SAVED.with_suffix(".rtc")
    f.save(UTC, 478850)
    f.PROVISIONAL.touch(mode=0o600)
    f.RTC.write_text("23")

  def test_reset_returns_unchanged_lower_bound_not_a_current_time(self):
    paths = (f.SAVED, self.anchor, f.PROVISIONAL, f.RTC)
    before = [p.read_bytes() for p in paths]
    self.assertEqual(f.reset_floor(18, UTC + 12.5), UTC)
    self.assertEqual([p.read_bytes() for p in paths], before)

  def test_wall_and_boot_boundaries(self):
    for offset, expected in ((-2, UTC), (-2.01, None), (20, UTC), (20.01, None)):
      with self.subTest(offset=offset):
        self.assertEqual(f.reset_floor(18, UTC + offset), expected)
    self.assertIsNone(f.reset_floor(0, UTC))
    f.RTC.write_text("185")
    self.assertEqual(f.reset_floor(180, UTC + 175), UTC)
    self.assertIsNone(f.reset_floor(180.01, UTC + 175))

  def test_live_counter_near_boot_and_strictly_behind_paired_counter(self):
    for tick, expected in ((16, UTC), (15, None), (78, UTC), (79, None), (0, None), ("invalid", None)):
      with self.subTest(tick=tick):
        f.RTC.write_text(str(tick))
        self.assertEqual(f.reset_floor(18, UTC), expected)
    f.save(UTC, 23)
    for tick in (23, 24):
      f.RTC.write_text(str(tick))
      self.assertIsNone(f.reset_floor(18, UTC))
    f.RTC.unlink()
    self.assertIsNone(f.reset_floor(18, UTC))

  def test_wrong_epoch_or_damaged_pair(self):
    f.save(UTC + 1)
    self.assertIsNone(f.reset_floor(18, UTC + 1))
    for path in (f.SAVED, self.anchor):
      with self.subTest(path=path.name):
        f.save(UTC, 478850)
        path.write_bytes(path.read_bytes()[:-3] + b"xx\n")
        self.assertIsNone(f.reset_floor(18, UTC))

  def test_shared_or_redirected_files(self):
    for path in (f.SAVED, self.anchor, f.PROVISIONAL):
      with self.subTest(path=path.name):
        path.chmod(0o640)
        self.assertIsNone(f.reset_floor(18, UTC))
        path.chmod(0o600)
        original = path.rename(path.with_suffix(".bak"))
        path.symlink_to(original)
        self.assertIsNone(f.reset_floor(18, UTC))
        path.unlink()
        original.rename(path)

  def test_requires_an_empty_regular_marker(self):
    duplicate = f.PROVISIONAL.with_suffix(".link")
    duplicate.hardlink_to(f.PROVISIONAL)
    self.assertIsNone(f.reset_floor(18, UTC))
    duplicate.unlink()
    f.PROVISIONAL.write_bytes(b"rtc hint")
    self.assertIsNone(f.reset_floor(18, UTC))
    f.PROVISIONAL.unlink()
    self.assertIsNone(f.reset_floor(18, UTC))
    os.mkfifo(f.PROVISIONAL, 0o600)
    self.assertIsNone(f.reset_floor(18, UTC))
