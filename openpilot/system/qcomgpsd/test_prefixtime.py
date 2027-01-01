import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from openpilot.system.qcomgpsd import health as h


class TestPreFixClock(unittest.TestCase):
  def setUp(self):
    self.clock = h.PreFixClock()

  def test_week_boundary_and_signed_difference(self):
    for t, week, tow in ((1, 2450, h.WEEK_MS-1500), (2, 2450, h.WEEK_MS-500), (3, 2451, 500)):
      self.clock.observe(t, week, tow, 6, 4)
    self.clock.compare(3.125, 2451, 635)
    self.assertEqual(self.clock.summary(3.125), "rx_first_s=1.00 rx_run_s=2.00 rx_fix_delta_ms=-10 rx_independent=?")

  def test_repeated_epochs_are_neither_fresh_nor_independent(self):
    for t, tow in ((1, 500), (1.01, 500), (3, 2500), (3.01, 2500), (6, 2500)):
      self.clock.observe(t, 2451, tow, 6, 4)
    self.clock.compare(6, 2451, 5500)
    self.assertIsNone(self.clock.span(6))
    self.assertEqual(self.clock.delta, "?")
    self.clock.observe(7, 2451, 6500, 6, 4)
    self.assertEqual(self.clock.span(7), 0)

  def test_missing_source_or_reset_counter_cannot_establish_continuity(self):
    for source, resets in ((255, 2), (6, None), (6, 0xffffffff)):
      with self.subTest(source=source, resets=resets):
        for t in range(1, 4):
          self.clock.observe(t, 2451, t*1000, source, resets)
        self.clock.compare(3, 2451, 3000)
        self.assertEqual(self.clock.first, 1)
        self.assertIsNone(self.clock.span(3))
        self.assertEqual(self.clock.delta, "?")

  def test_counter_source_discontinuity_and_stale_sample(self):
    for step in ((4, 2451, 4501, 6, 4), (4, 2451, 2999, 6, 4), (4, 2451, 4000, 8, 4),
                 (4, 2451, 4000, 6, 5), (6, 2451, 6000, 6, 4), (4, 1427, 4000, 6, 4)):
      with self.subTest(step=step):
        clock = h.PreFixClock()
        for t in range(1, 4):
          clock.observe(t, 2451, t*1000, 6, 4)
        clock.observe(*step)
        self.assertEqual(clock.span(step[0]), 0)
        self.assertEqual(clock.first, 1)
        clock.compare(step[0], 2451, 4000)
        self.assertEqual(clock.delta, "?")

  def test_invalid_time_week_ambiguity_and_missing_fix_do_not_compare(self):
    for week, tow in ((0, 0), (65535, 0), (2451, h.WEEK_MS), (2451, None)):
      self.clock.observe(0, week, tow, 6, 4)
      self.assertIsNone(self.clock.first)
    for t in range(1, 4):
      self.clock.observe(t, 1427, t*1000, 6, 4)
    for t, week, tow in ((3, 2451, 3000), (3, 1427, None), (5.6, 1427, 5600)):
      self.clock.compare(t, week, tow)
      self.assertEqual(self.clock.delta, "?")
    self.clock.observe(4, 65535, 4000, 6, 4)
    self.assertIsNone(self.clock.span(4))

  def test_diagnostic_uses_only_paired_native_first_fix_not_wall_clock(self):
    log = Mock()
    with patch.object(h, "start_observer"), patch.object(h.time, "monotonic", return_value=10.) as boot, \
         patch.object(h.time, "time", side_effect=[1., 10., 1000000000.]):
      obs = h.GnssHealth(log)
      for t in range(1, 4):
        boot.return_value = 10+t
        obs.receiver_clock(NS(gpsWeek=2451, gpsMilliseconds=t*1000, gpsClockTimeUncertaintyMs=0, gpsLeapSeconds=18,
                              gpsLeapSecondsUncertainty=0, gpsClockSource=6, clockResets=4, sv=[]))
      obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2451, "q_GpsFixTimeMs": 3000})
      obs.position(NS(hasFix=False, verticalAccuracy=500.))
      self.assertIn("rx_run_s=2.00 rx_fix_delta_ms=?", obs.diagnostics())
      boot.return_value = 13.25
      obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2451, "q_GpsFixTimeMs": 3200})
      obs.position(NS(hasFix=True, verticalAccuracy=6.))
      self.assertIn("rx_fix_delta_ms=50 rx_independent=?", log.info.call_args.args[0])
      self.assertNotIn("rx_first_s=", obs.diagnostics())
