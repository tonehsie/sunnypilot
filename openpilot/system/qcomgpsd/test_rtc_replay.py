"""RTC replay policy: no actual device clock, GNSS receiver or external state."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpilot.system.qcomgpsd import time_floor as f

UTC = 1798718400
RTC = 2000000


class TestReplayTier(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    for name in ("SAVED", "RTC", "PROVISIONAL"):
      self.enterContext(patch.object(f, name, Path(tmp.name) / name))

  def boot(self, elapsed, spans=1, error=1):
    f.SAVED.unlink(missing_ok=True)
    for i in range(spans, -1, -1):
      f.save(UTC - 900*i, RTC - (900-error)*i)
    f.PROVISIONAL.touch(mode=0o600)
    self.assertTrue(f.record_hint(UTC, UTC+elapsed-16, 7.6))
    f.RTC.write_text(str(RTC+elapsed))
    return 23.6, UTC+elapsed

  def test_route36_checked_pair_and_time_only_do_not_mutate_clock_files(self):
    boot, wall = self.boot(76+16, error=2)
    paths = (f.SAVED, f.SAVED.with_suffix(".rtc"), f.RTC, f.PROVISIONAL)
    before = [p.read_bytes() for p in paths]
    with patch.object(f, "load", side_effect=AssertionError("time hint must not reopen the saved pair")):
      self.assertEqual(f.receiver_hint(boot, wall), wall)
    self.assertEqual(f.replay_tier(boot, wall), 12)
    self.assertEqual([p.read_bytes() for p in paths], before)

  def test_replay_cutoffs_leave_longer_time_only_hints_available(self):
    for elapsed, spans, expected in ((43200, 1, 12), (43201, 1, None), (43201, 2, 24),
                                     (86400, 2, 24), (86401, 2, None), (259200, 3, None)):
      with self.subTest(elapsed=elapsed, spans=spans):
        boot, wall = self.boot(elapsed, spans)
        self.assertEqual(f.receiver_hint(boot, wall), wall)
        self.assertEqual(f.replay_tier(boot, wall), expected)
        f.RTC.write_text(str(RTC+elapsed+1))
        if elapsed in (43200, 86400):
          self.assertIsNone(f.replay_tier(boot, wall))

  def test_overnight_needs_tighter_verified_history_and_live_samples(self):
    args = self.boot(47732, spans=3, error=2)
    self.assertIsNone(f.replay_tier(*args))
    boot, wall = self.boot(47732, spans=2)
    self.assertEqual(f.replay_tier(boot, wall), 24)
    for now, clock in ((boot, wall+2), (boot+1.4, wall+1.4)):
      self.assertIsNotNone(f.receiver_hint(now, clock))
      self.assertIsNone(f.replay_tier(now, clock))

  def test_replaced_unqualified_or_corrupt_anchor_is_not_reused(self):
    args = self.boot(100)
    for stamp in (f"{UTC}:{RTC}", f"{UTC}:{RTC+1}:checked:1", f"{UTC}:{RTC}:checked:2"):
      f._write_record(f.SAVED.with_suffix(".rtc"), stamp.encode())
      self.assertIsNone(f.replay_tier(*args))
    f.save(UTC+900, RTC+900)
    self.assertIsNone(f.replay_tier(*args))
    f.SAVED.write_bytes(b"broken")
    self.assertIsNone(f.replay_tier(*args))

  def test_live_rtc_reset_expired_marker_and_invalid_clock(self):
    boot, wall = self.boot(100)
    for tick in (0, 5, RTC+84, RTC+103):
      f.RTC.write_text(str(tick))
      self.assertIsNone(f.replay_tier(boot, wall))
    f.RTC.write_text(str(RTC+100))
    self.assertIsNone(f.replay_tier(boot, wall+3))
    f.RTC.write_text(str(RTC+205))
    self.assertIsNone(f.replay_tier(boot+105, wall+105))
    f._write_record(f.PROVISIONAL, f"{UTC}:{RTC}:0:0:1".encode())
    f.RTC.write_text(str(RTC+10))
    self.assertIsNone(f.replay_tier(10, UTC+10))
    f.PROVISIONAL.unlink()
    self.assertIsNone(f.replay_tier(boot, wall))
