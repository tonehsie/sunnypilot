"""DIAG startup regressions. No physical serial port, GPIO or real sleeps."""
import errno
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from openpilot.common.serial import SerialException

from openpilot.system.qcomgpsd import modemdiag as d


class TestDiagPort(unittest.TestCase):
  def setUp(self):
    self.log = Mock()
    self.now = 24.25
    self.sleep = Mock(side_effect=self.advance)
    self.enterContext(patch.object(d, "time", NS(monotonic=lambda: self.now, sleep=self.sleep)))
    self.os = self.enterContext(patch.object(d, "os"))
    self.os.stat.return_value = NS(st_mode=0o20660, st_uid=0, st_gid=20)
    self.os.geteuid.return_value = self.os.getegid.return_value = 1000
    self.os.getgroups.return_value = [20, 1001]

  def advance(self, seconds):
    self.now += seconds

  def test_immediate_success_opens_only_once_and_keeps_exclusive_mode(self):
    with patch.object(d, "Serial") as serial:
      diag = d.ModemDiag(startup_timeout=30., log=self.log)
    serial.assert_called_once_with("/dev/ttyUSB0", baudrate=115200, rtscts=True, dsrdtr=True, timeout=0, exclusive=True)
    self.assertIs(diag.serial, serial.return_value)
    self.sleep.assert_not_called()
    self.log.warning.assert_not_called()
    self.assertIn("wait=0.00s attempts=1", self.log.info.call_args.args[0])

  def test_device_appears_then_permissions_settle(self):
    port = Mock()
    self.os.stat.side_effect = [FileNotFoundError(errno.ENOENT, "not ready"), self.os.stat.return_value]
    with patch.object(d, "Serial", side_effect=[SerialException(errno.ENOENT, "missing"),
                                               SerialException(errno.EACCES, "denied"),
                                               PermissionError(errno.EPERM, "denied"), port]) as serial:
      diag = d.ModemDiag(startup_timeout=30., log=self.log)
    self.assertIs(diag.serial, port)
    self.assertEqual(serial.call_count, 4)
    self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [.5, .5, .5])
    self.log.warning.assert_called_once()
    self.assertIn("stat_errno=2", self.log.warning.call_args.args[0])
    self.assertIn("wait=1.50s attempts=4 mode=0660 uid=0 gid=20 euid=1000 group_member=True", self.log.info.call_args.args[0])
    port.flush.assert_called_once()
    port.reset_input_buffer.assert_called_once()
    port.reset_output_buffer.assert_called_once()

  def test_actual_serial_wraps_os_denial_and_times_out(self):
    # Exercise the openpilot Serial os.open -> SerialException path seen on AGNOS.
    with patch("openpilot.common.serial.os.open", side_effect=PermissionError(errno.EACCES, "denied")) as opened:
      with self.assertRaises(SerialException) as caught:
        d.ModemDiag(startup_timeout=30., log=self.log)
    self.assertEqual(caught.exception.errno, errno.EACCES)
    self.assertEqual(opened.call_count, 60)
    self.assertEqual(self.now, 54.25)
    self.log.warning.assert_called_once()
    self.log.error.assert_called_once()
    self.assertIn("timeout", self.log.error.call_args.args[0])
    self.assertIn("wait=30.00s attempts=60 errno=13 reason=EACCES", self.log.error.call_args.args[0])

  def test_deadline_includes_time_in_open_and_limits_final_sleep(self):
    def slow_open(*args, **kwargs):
      self.advance(29.875)
      raise PermissionError(errno.EACCES, "denied")
    with patch.object(d, "Serial", side_effect=slow_open) as serial, self.assertRaises(PermissionError):
      d.ModemDiag(startup_timeout=30., log=self.log)
    serial.assert_called_once()
    self.sleep.assert_called_once_with(.125)

  def test_unrelated_errors_and_legacy_callers_do_not_retry(self):
    for code, timeout in [(errno.EIO, 30.), (errno.EBUSY, 30.), (errno.EAGAIN, 30.), (errno.EACCES, 0.)]:
      with self.subTest(code=code), patch.object(d, "Serial", side_effect=SerialException(code, "failed")) as serial:
        with self.assertRaises(SerialException) as caught:
          d.ModemDiag(startup_timeout=timeout, log=self.log)
        self.assertEqual(caught.exception.errno, code)
        serial.assert_called_once()
        self.sleep.assert_not_called()

  def test_stop_during_retry_exits_without_opening_again(self):
    self.sleep.side_effect = SystemExit(0)
    with patch.object(d, "Serial", side_effect=PermissionError(errno.EACCES, "denied")) as serial:
      with self.assertRaises(SystemExit):
        d.ModemDiag(startup_timeout=30., log=self.log)
    serial.assert_called_once()
    self.log.error.assert_not_called()
