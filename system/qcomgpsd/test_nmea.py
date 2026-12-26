"""Synthetic EG25 data only. Tests never open a physical modem."""
import errno
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from openpilot.system.qcomgpsd import compare_fixes, fix_history as hist, health, nmea as n


def frame(body):
  data = body.encode()
  check = 0
  for b in data:
    check ^= b
  return b"$" + data + f"*{check:02X}\r\n".encode()


GGA = "GNGGA,123456.00,2350.1234,N,12030.0000,E,1,08,1.1,99.1,M,0,M,,"
RMC = "GPRMC,123456.00,A,2350.1234,N,12030.0000,E,0.0,0.0,010126,,,A"
NO_FIX = "GPGGA,123455.00,,,,,0,00,,,,,,,"


class TestParser(unittest.TestCase):
  def test_rmc_and_gga_can_arrive_in_either_order(self):
    for a, b in ((RMC, GGA), (GGA, RMC)):
      stream = n.Stream()
      stream.feed(frame(NO_FIX), .5)
      self.assertEqual((stream.last_quality, stream.last_used, stream.first), (0, 0, None))
      stream.feed(frame(a), 3.1)
      stream.feed(frame(b), 3.8)
      self.assertEqual((stream.first, stream.quality, stream.used), (3.1, 1, 8))
      stream.feed(frame(GGA.replace(",1,08,", ",2,11,")), 6)
      self.assertEqual((stream.first, stream.quality, stream.used), (3.1, 1, 8))
      self.assertEqual((stream.last_quality, stream.last_used), (2, 11))

  def test_partial_multiple_lines_checksum_and_unknown_sentence(self):
    stream = n.Stream()
    ok = frame(GGA)
    stream.feed(ok.replace(b"123456", b"123450") + b"$GPGGA,*xx\n" + frame("GNGSV,1,1,1") + ok[:12], 1.)
    self.assertFalse(stream.seen)
    stream.feed(ok[12:] + frame(RMC).replace(b"\r\n", b"\n"), 1.5)
    self.assertEqual((stream.gga, stream.rmc), (1.5, 1.5))
    self.assertNotIn("2350", repr(vars(stream)))

  def test_discard_invalid_or_estimated_reports(self):
    for bad in (RMC.replace(",A,", ",V,"), RMC[:-1]+"E", RMC[:-1]+"N", RMC[:-1]+"S",
                GGA.replace("123456", "246000"), GGA.replace("2350", "2360"), GGA.replace("12030", "18030"),
                GGA.replace(",N,", ",E,"), GGA.replace(",08,", ",00,"), GGA.replace(",08,", ",X,"),
                GGA.replace(",1,08,", ",6,08,"), GGA.replace(",1,08,", ",8,08,"), "GPGGA", "GNRMC"):
      stream = n.Stream()
      stream.feed(frame(bad), 1.)
      self.assertIsNone(stream.first, bad)

  def test_long_binary_input_cannot_grow_tail(self):
    stream = n.Stream()
    stream.feed(b"\xff"*4096, 1.)
    self.assertLessEqual(len(stream.tail), n.MAX_LINE)
    stream.feed(b"\n$GP\xff*00\r" + frame(GGA), 3.)
    self.assertEqual(stream.gga, 3.)


class TestSessions(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    self.enterContext(patch.object(hist, "TABLE", self.root/"history.tsv"))
    self.enterContext(patch.object(hist, "BOOT_ID", self.root/"boot_id"))
    hist.BOOT_ID.write_text("550e8400-e29b-41d4-a716-446655440000")
    self.enterContext(patch.object(n, "DISABLE", self.root/"disable"))
    self.enterContext(patch.object(health, "PENDING", self.root/"assist"))
    self.start = health.start_observer
    self.enterContext(patch.object(health, "start_observer"))
    self.clock = self.enterContext(patch.object(n.time, "monotonic", return_value=72.7))
    self.log = Mock()
    self.obs = health.GnssHealth(self.log)

  def play(self, events):
    # A real nonblocking pipe substitutes for the output-only USB data stream.
    rd, wr = os.pipe()
    os.set_blocking(rd, False)
    actions = iter(events)
    def advance(_):
      elapsed, data, src, valid = next(actions)
      self.clock.return_value = self.obs.start + elapsed
      if data:
        os.write(wr, data)
      if src is not None:
        self.obs.raw_position({"u_PosSource": src, "w_GpsWeekNumber": 2450})
      if valid is not None:
        self.obs.position(NS(hasFix=valid, verticalAccuracy=7.5 if valid else 500.))
    try:
      with patch.object(n, "connect", return_value=(rd, "listening")), patch.object(n.time, "sleep", side_effect=advance):
        n.monitor(self.obs)
      with self.assertRaises(OSError):
        os.fstat(rd)
    finally:
      os.close(wr)
    return hist.read_rows()[-1]

  def test_receiver_314_seconds_source2_is_not_a_fix(self):
    row = self.play([(18.3, frame(NO_FIX), 4, None), (35., None, 4, None),
                     (38.2, frame(RMC), None, None), (38.4, frame(GGA), 4, None),
                     (309., None, 1, None), (313.4, None, 2, False),
                     (314.4, None, 2, True), (320., None, 2, True)])
    self.assertEqual((row["src1_s"], row["src2_s"], row["diag_s"]), ("309.0", "313.4", "314.4"))
    self.assertEqual((row["rmc_s"], row["gga_s"], row["lead_s"]), ("38.2", "38.4", "276.2"))
    self.assertEqual((row["gga_q"], row["gga_used"], row["state"]), ("1", "8", "complete"))
    self.assertIn("first1_s=309.0 first2_s=313.4 native_s=314.4", str(self.log.info.call_args_list))
    self.assertEqual(self.obs.invalid_count, 1)
    for secret in ("2350.1234", "12030.0000", "GNGGA", "GPRMC", "550e8400"):
      self.assertNotIn(secret, str(self.log.info.call_args_list)+hist.TABLE.read_text()+hist.report())

  def test_native_first_does_not_stop_nmea(self):
    row = self.play([(1., None, 2, True), (35., None, None, None),
                     (72., frame(GGA), None, None), (78., None, None, None)])
    self.assertEqual(row["lead_s"], "-71.0")
    self.assertEqual(row["src1_s"], "?")
    self.assertEqual(row["rmc_s"], "?")
    self.assertIn("no_nmea", str(self.log.info.call_args_list))

  def test_nmea_alone_does_not_create_native_fix_or_cancel_assistance(self):
    health.PENDING.touch()
    row = self.play([(4., frame(GGA), 4, None), (5., frame(RMC), 1, None),
                     (n.LIMIT, None, None, None)])
    self.assertEqual((row["nmea_s"], row["diag_s"], row["lead_s"], row["state"]), ("4.0", "?", "?", "timeout"))
    self.assertFalse(self.obs.first_fix)
    self.assertEqual(self.obs.position_count, 0)
    self.assertTrue(health.PENDING.exists())

  def test_no_port_still_keeps_diag_and_close_on_disconnect(self):
    self.obs.first_valid_s = 1.2
    with patch.object(n, "connect", return_value=(None, "permission")):
      n.monitor(self.obs)
    self.assertEqual(hist.read_rows()[0]["state"], "permission")
    rd, wr = os.pipe()
    os.close(wr)
    with patch.object(n, "connect", return_value=(rd, "listening")):
      n.monitor(self.obs)
    row = hist.read_rows()[-1]
    self.assertEqual((row["state"], row["nmea_s"], row["diag_s"]), ("disconnected", "?", "1.2"))
    with self.assertRaises(OSError):
      os.fstat(rd)

  def test_disable_no_device_access(self):
    n.DISABLE.touch()
    with patch.object(n, "connect") as connect:
      n.monitor(self.obs)
    connect.assert_not_called()
    self.assertFalse(hist.TABLE.exists())

  def test_webssh_report_distinguishes_repeat_and_unknown_fields(self):
    self.play([(10., frame(GGA), 1, None), (30., None, 2, False),
               (31., None, 2, True), (37., None, None, None)])
    hist.History(501.).save(NS(first_source1=None, first_source2=None, first_valid_s=None),
                            n.Stream(), None, "no_port")
    with patch.dict(sys.modules, {"system.qcomgpsd.fix_history": hist}), patch.object(sys, "argv", ["compare_fixes", "--boots"]), \
         patch("sys.stdout", new_callable=io.StringIO) as stdout:
      compare_fixes.main()
    output = stdout.getvalue()
    self.assertIn("首 72.7 10.0 10.0 30.0 31.0 21.0 1/8 complete", output)
    self.assertIn("續 501.0 ? ? ? ? ? ?/? no_port", output)
    self.assertNotIn("最快", output)

  def test_thread_failed_to_start_and_native_fix_still_published_to_observer(self):
    with patch("threading.Thread.start", side_effect=RuntimeError):
      self.start(self.obs)
    self.obs.position(NS(hasFix=True, verticalAccuracy=5.))
    self.assertTrue(self.obs.first_fix)
    self.assertFalse(hist.TABLE.exists())

  def test_bounded_history_restarts_and_unknown_boot(self):
    with patch.object(hist, "MAX_ROWS", 3):
      for i in range(4):
        history = hist.History(self.obs.start+i)
        for _ in range(2):
          history.save(self.obs, n.Stream(), None, "no_port")
      self.assertEqual([r["run"] for r in hist.read_rows()], ["2", "3", "4"])
      hist.BOOT_ID.write_text("550e8400-e29b-41d4-a716-446655440001")
      hist.History(25.).save(self.obs, n.Stream(), None, "no_port")
      self.assertEqual([r["run"] for r in hist.read_rows()], ["3", "4", "1"])
      self.assertIn("續", hist.report())
      self.assertEqual(hist.TABLE.stat().st_mode & 0o777, 0o600)
      hist.BOOT_ID.unlink()
      hist.History(87.).save(self.obs, n.Stream(), None, "no_port")
      self.assertEqual(hist.read_rows()[-1]["run"], "?")

  def test_unreadable_history_does_not_prevent_fix(self):
    hist.TABLE.write_text("bad")
    self.assertIn("無法", hist.report())
    health._run_observer(self.obs)
    self.assertIn("monitor unavailable", str(self.log.warning.call_args_list))
    self.obs.position(NS(hasFix=True, verticalAccuracy=1.))
    self.assertTrue(self.obs.first_fix)
    self.assertEqual(hist.TABLE.read_text(), "bad")

  def test_full_disk_leaves_previous_file_closes_reader_and_preserves_diag(self):
    hist.History(2.).save(self.obs, n.Stream(), None, "no_port")
    previous = hist.TABLE.read_bytes()
    rd, wr = os.pipe()
    self.addCleanup(os.close, wr)
    os.set_blocking(rd, False)
    with patch.object(n, "connect", return_value=(rd, "listening")), patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "full")):
      health._run_observer(self.obs)
    with self.assertRaises(OSError):
      os.fstat(rd)
    self.assertEqual(hist.TABLE.read_bytes(), previous)
    self.assertEqual(len(list(self.root.iterdir())), 2)
    self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2450})
    self.obs.position(NS(hasFix=True, verticalAccuracy=1.8))
    self.assertEqual(self.obs.position_count, 1)
    self.assertTrue(self.obs.first_fix)

  def test_background_import_failure_is_contained(self):
    with patch.object(n, "monitor", side_effect=ImportError("optional")):
      health._run_observer(self.obs)
    self.assertIn("ImportError", str(self.log.warning.call_args_list))
    self.obs.position(NS(hasFix=True, verticalAccuracy=1.1))
    self.assertTrue(self.obs.first_fix)


class TestNmeaPort(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    self.enterContext(patch.object(n, "TTY", self.root/"tty"))
    self.enterContext(patch.object(n, "PORT", self.root/"missing-port"))
    self.parent = self.root/"usb"
    for i in (0, 1):
      target = self.parent/f"if{i}"
      (target/f"ttyUSB{i}").mkdir(parents=True)
      (target/"bInterfaceNumber").write_text(f"0{i}")
      tty = n.TTY/f"ttyUSB{i}"
      tty.mkdir(parents=True)
      (tty/"device").symlink_to(target/f"ttyUSB{i}")
    (self.parent/"idVendor").write_text("2c7c")
    (self.parent/"idProduct").write_text("0125")

  def test_matches_only_same_eg25_composite_device_and_interface(self):
    self.assertTrue(n.nmea_device())
    (self.parent/"idProduct").write_text("0121")
    self.assertFalse(n.nmea_device())
    (self.parent/"idProduct").write_text("0125")
    (self.parent/"if1"/"bInterfaceNumber").write_text("02")
    self.assertEqual(n.connect(), (None, "wrong_device"))
    (self.parent/"if1"/"bInterfaceNumber").write_text("01")
    (self.parent/"if0").rename(self.root/"if0")
    path = n.TTY/"ttyUSB0"/"device"
    path.unlink()
    path.symlink_to(self.root/"if0"/"ttyUSB0")
    self.assertFalse(n.nmea_device())

  def test_missing_busy_or_read_error_is_not_a_fallback_to_another_port(self):
    self.assertEqual(n.connect(), (None, "no_port"))
    for err, label in ((errno.EBUSY, "busy"), (errno.EAGAIN, "busy"), (errno.EACCES, "permission"), (errno.EIO, "open_error")):
      with patch.object(n, "open_reader", side_effect=OSError(err, "test")) as opened:
        self.assertEqual(n.connect(), (None, label))
        opened.assert_called_once()

  def test_pseudoterminal_read_only_and_no_tty_setting_changes(self):
    import termios
    master, slave = os.openpty()
    self.addCleanup(os.close, master)
    self.addCleanup(os.close, slave)
    # Only configure the simulated port in this test; the monitor must never reconfigure it.
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    before = termios.tcgetattr(slave)
    info = os.fstat(slave)
    (n.TTY/"ttyUSB1"/"dev").write_text(f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}")
    with patch.object(n, "PORT", Path(os.ttyname(slave))):
      os.write(master, frame(NO_FIX))
      n.select.select([slave], [], [], .25)
      fd, state = n.open_reader()
      self.assertEqual(state, "listening")
      self.addCleanup(os.close, fd)
      flags = n.fcntl.fcntl(fd, n.fcntl.F_GETFL)
      self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
      self.assertTrue(flags & os.O_NONBLOCK)
      self.assertIsNone(n.read_available(fd))
      os.write(master, frame(GGA))
      self.assertTrue(n.select.select([fd], [], [], .25)[0])
      stream = n.Stream()
      stream.feed(n.read_available(fd), 1.)
      self.assertEqual((stream.gga, stream.used), (1., 8))
      self.assertEqual(before, termios.tcgetattr(slave))
      self.assertFalse(n.select.select([master], [], [], 0)[0])
