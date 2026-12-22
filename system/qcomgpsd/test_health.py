"""No modem, network, wall-clock adjustments or device parameters are touched."""
import datetime as dt
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from system.qcomgpsd import health as h, xtra as x
from system.qcomgpsd.structs import oemdre_measurement_report, parse_struct, position_report
from system.qcomgpsd.test_xtra import BODY, GOOD, NOW, Port, reply


def clock_reply(data=None, code=0, stderr=b""):
  return NS(stdout=reply() if data is None else data, returncode=code, stderr=stderr)


class TestEG25(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for name in ("CACHE", "SENT", "DISABLE", "OFFROAD", "ONROAD", "NTP_SYNC", "CLOCK_REF", "PENDING"):
      self.enterContext(patch.object(x, name, root / name))
    x.ONROAD.write_bytes(b"0")
    self.enterContext(patch.object(x.time_floor, "SAVED", root / "floor"))
    self.enterContext(patch.object(x.time_floor, "RTC", root / "since_epoch"))
    self.enterContext(patch.object(x, "_with_modem",
                                   side_effect=lambda ready, action, **kw: action(self.port) if ready() else "skipped"))
    self.enterContext(patch.object(x.time_floor, "PROVISIONAL", root / "provisional"))
    self.enterContext(patch.object(x.time_floor, "min_date", return_value=dt.datetime(2025, 1, 1)))
    self.enterContext(patch.object(h, "PENDING", x.PENDING))
    self.mono = self.enterContext(patch.object(x.time, "monotonic", return_value=20.))
    self.wall = self.enterContext(patch.object(x.time, "time", return_value=NOW))
    self.valid = self.enterContext(patch.object(x, "system_time_valid", return_value=True))
    self.enterContext(patch.object(x, "min_date", return_value=dt.datetime(2025, 1, 1)))
    self.log = Mock()
    self.worker = x.Assistance()
    self.port = Port()
    self.obs = h.GnssHealth(self.log)
    self.track = NS(source="gps", sv=[NS(observationState=NS(raw=5), carrierNoise=3950)])
    self.bad = NS(hasFix=False, verticalAccuracy=500.)
    self.good = NS(hasFix=True, verticalAccuracy=6.)

  def test_https_consensus_no_redirects_or_insecure_clock(self):
    with patch.object(x.subprocess, "run", return_value=clock_reply()) as net:
      self.assertEqual(x.network_utc(), NOW)
      self.assertEqual(net.call_count, 2)
      for i, call in enumerate(net.call_args_list):
        args = call.args[0]
        self.assertEqual(args[-1], x.URLS[i])
        self.assertEqual(args[args.index("--connect-timeout")+1], "2")
        self.assertEqual(args[args.index("--max-time")+1], "3")
        self.assertEqual(call.kwargs["timeout"], 4)
        self.assertEqual(args[args.index("--write-out")+1], x.CLOCK_WRITE_OUT)
        self.assertIn("wlan0", args)
        self.assertNotIn("-k", args)
        self.assertNotIn("-L", args)
    for raw in (reply(NOW+10), reply().replace(b"200", b"302", 1), reply().replace(b"Date:", b"Age: 999\r\nDate:")):
      with patch.object(x.subprocess, "run", side_effect=[clock_reply(), clock_reply(raw)]), self.assertRaises(ValueError):
        x.network_utc()

  def test_wifi_measured_round_trips_and_curl_diagnostics(self):
    # Replay the two 3X requests with timings on stderr, never in the Date header.
    samples = iter([(0.878762, clock_reply(stderr=b"\nEG25_TIME 200 0.054744 0.100000 0.674429 0.878762\n")),
                    (1.026015, clock_reply(reply(NOW+1), stderr=b"\nEG25_TIME 200 0.077164 0.110000 0.812703 1.026015\n"))])

    def probe(*args, **kwargs):
      duration, response = next(samples)
      self.mono.return_value += duration
      return response

    with patch.object(x.subprocess, "run", side_effect=probe):
      self.assertAlmostEqual(x.network_utc(self.log), NOW+1)
    lines = [call.args[0] for call in self.log.info.call_args_list if "EG25 clock:" in call.args[0]]
    self.assertEqual(len(lines), 2)
    self.assertIn("site=1 curl=0 elapsed=0.879s http=200", lines[0])
    self.assertIn("site=2 curl=0 elapsed=1.026s http=200", lines[1])
    self.assertIn("tls=0.812703s total=1.026015s", lines[1])

  def test_wifi_slow_second_reply_rejected_even_with_http_200(self):
    self.valid.return_value = False
    x.OFFROAD.write_bytes(b"1")
    setter = Mock()
    with patch.object(x.subprocess, "run", return_value=clock_reply()):
      self.mono.side_effect = [20., 20., 20., 22., 22., 24.01]
      self.worker.sync(lambda: True, setter, self.log)
    self.assertIn("site=2 curl=0 elapsed=2.010s rejected=slow", self.log.warning.call_args.args[0])
    self.assertFalse(x.CLOCK_REF.exists())
    setter.assert_not_called()

  def test_wifi_timeout_retry_and_stop_after_verified_time(self):
    self.valid.return_value = False
    x.OFFROAD.write_bytes(b"1")
    setter = Mock()
    timeout = clock_reply(code=28, stderr=b"private error details\nEG25_TIME 000 0.05 0.10 0 2.00\n")
    with patch.object(x.subprocess, "run", side_effect=[timeout, clock_reply(), clock_reply()]) as net:
      self.worker.sync(lambda: True, setter, self.log)
      msg = self.log.warning.call_args.args[0]
      self.assertIn("site=1 curl=28", msg)
      self.assertIn("http=000", msg)
      self.assertNotIn("private", msg)
      self.assertFalse(x.CLOCK_REF.exists())
      setter.assert_not_called()
      self.mono.return_value += 9.99
      self.worker.sync(lambda: True, setter, self.log)
      self.assertEqual(net.call_count, 1)
      self.mono.return_value = 30.
      self.worker.sync(lambda: True, setter, self.log)
      setter.assert_called_once()
      self.assertEqual(net.call_count, 3)
      self.valid.return_value = True
      self.mono.return_value += 10
      self.wall.return_value += 10
      self.worker.sync(lambda: True, setter, self.log)
      self.assertEqual(net.call_count, 3)

  def test_wifi_late_retry_and_failing_subprocess(self):
    self.mono.return_value = 180.
    setter = Mock()
    with patch.object(x.subprocess, "run", side_effect=[x.subprocess.TimeoutExpired("curl", 4), FileNotFoundError(2, "curl")]) as net:
      self.worker.sync(lambda: True, setter, self.log)
      self.assertIn("python_timeout", self.log.warning.call_args.args[0])
      self.mono.return_value += 299
      self.worker.sync(lambda: True, setter, self.log)
      self.assertEqual(net.call_count, 1)
      self.mono.return_value += 1
      self.worker.sync(lambda: True, setter, self.log)
      self.assertIn("errno=2", self.log.warning.call_args.args[0])
      self.assertEqual(net.call_count, 2)
    self.assertFalse(x.CLOCK_REF.exists())
    setter.assert_not_called()

  def test_wifi_cert_failure_or_bad_date_never_steps_clock(self):
    self.valid.return_value = False
    x.OFFROAD.write_bytes(b"1")
    setter = Mock()
    for reply2, reason in [(clock_reply(code=60), "curl=60"),
                           (clock_reply(reply().replace(b"Date:", b"Date: invalid\r\nX-Other:")), "rejected=date"),
                           (clock_reply(reply(NOW+10)), "rejected=sites_disagree")]:
      with patch.object(x.subprocess, "run", side_effect=[clock_reply(), reply2]):
        self.worker.sync(lambda: True, setter, self.log)
        self.assertIn(reason, self.log.warning.call_args.args[0])
        self.assertFalse(x.CLOCK_REF.exists())
        setter.assert_not_called()
        self.mono.return_value += 10

  def test_car_starts_during_second_probe(self):
    self.valid.return_value = False
    x.OFFROAD.write_bytes(b"1")
    setter = Mock()

    def probe(args, **kwargs):
      if args[-1] == x.URLS[1]:
        x.OFFROAD.write_bytes(b"0")
      return clock_reply()

    with patch.object(x.subprocess, "run", side_effect=probe):
      self.worker.sync(lambda: True, setter, self.log)
    self.assertTrue(x.CLOCK_REF.exists())
    setter.assert_not_called()

  def test_wifi_time_does_not_step_onroad_clock(self):
    setter = Mock()
    self.valid.return_value = False
    self.wall.return_value = NOW - 23484025
    with patch.object(x, "network_utc", return_value=NOW) as net:
      self.worker.sync(lambda: False, setter, self.log)
      net.assert_not_called()
      self.worker.sync(lambda: True, setter, self.log)
      self.mono.return_value += 1
      self.worker.sync(lambda: True, setter, self.log)
      net.assert_called_once()
      setter.assert_not_called()
      self.assertEqual(x.startup_clock()(), NOW + 1)
      self.mono.return_value += 120
      self.assertIsNone(x.startup_clock())
      x.OFFROAD.write_bytes(b"1")
      self.worker.sync(lambda: True, setter, self.log)
      setter.assert_called_once_with(dt.datetime.fromtimestamp(NOW, dt.UTC).replace(tzinfo=None))

  def test_valid_system_clock_never_overridden_by_worker(self):
    x.OFFROAD.write_bytes(b"1")
    setter = Mock()
    with patch.object(x, "network_utc", return_value=NOW+999):
      self.worker.sync(lambda: True, setter, self.log)
    setter.assert_not_called()
    self.assertIsNone(x.startup_clock())
    x.NTP_SYNC.touch()
    with patch.object(x, "network_utc") as net:
      self.worker.sync(lambda: True, setter, self.log)
      net.assert_not_called()
    self.assertEqual(x.startup_clock()(), NOW)

  def cold_boot(self):
    x.time_floor.save(NOW - 86400)
    self.valid.return_value = False
    self.wall.return_value = 1774359975  # 3X cold boot on 2026-03-24
    x.OFFROAD.write_bytes(b"1")

    def apply(value):
      self.wall.return_value = value.replace(tzinfo=dt.UTC).timestamp()
      self.valid.return_value = True

    return Mock(side_effect=apply)

  def begin_rtc_boot(self):
    setter = self.cold_boot()
    x.time_floor.save(1797931196, 2000785)
    x.time_floor.RTC.write_text("2001270\n")
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_not_called()
    self.mono.return_value += 2.
    x.time_floor.RTC.write_text("2001272\n")
    return setter

  def test_measured_487_second_gap_and_ntp_crosscheck(self):
    setter = self.begin_rtc_boot()
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_called_once_with(dt.datetime(2026, 12, 22, 9, 28, 3))
    self.assertEqual(self.wall.return_value, 1797931683)
    self.assertTrue(self.worker.provisional())
    self.assertIsNone(x.startup_clock())
    self.assertFalse(self.worker.clock_ok())
    self.assertEqual(x.time_floor.load(), 1797931196)
    self.assertEqual(x.time_floor.RTC.read_text(), "2001272\n")
    self.wall.return_value += 1
    x.NTP_SYNC.touch()
    self.worker.sync(lambda: False, setter, self.log)
    self.assertIn("RTC compared error_s=-1 elapsed_s=487", str(self.log.info.call_args_list))
    self.assertEqual(x.time_floor.rtc_anchor(1797931684), 2001272)
    self.assertEqual(x.startup_clock()(), 1797931684)
    self.assertFalse(self.worker.provisional())
    self.assertEqual(x.time_floor.SAVED.with_suffix(".rtc").stat().st_mode & 0o077, 0)

  def test_rtc_correction_retries_a_deferred_tls_check_without_trusting_rtc(self):
    setter = self.begin_rtc_boot()
    self.worker.next_sync = self.mono.return_value + 8
    with patch.object(x, "network_utc", side_effect=x.ClockCheckError("curl=60")) as net:
      self.worker.sync(lambda: True, setter, self.log)
    net.assert_called_once()
    self.assertTrue(self.worker.provisional())
    self.assertIsNone(x.startup_clock())
    self.assertFalse(self.worker.clock_ok())

  def test_rtc_boot_fallback_on_counter_fault(self):
    for raw in ("0", "-2", "2000700", "2000790", "2001270", "2001299", "2605601", "9999999999", "bad"):
      with self.subTest(raw=raw):
        x.time_floor.PROVISIONAL.unlink(missing_ok=True)
        self.worker = x.Assistance()
        setter = self.begin_rtc_boot()
        x.time_floor.RTC.write_text(raw)
        self.worker.sync(lambda: False, setter, self.log)
        self.assertEqual(self.wall.return_value, 1797931196)
        self.assertTrue(self.worker.provisional())
        self.assertIsNone(x.startup_clock())

  def test_rtc_pair_missing_damaged_or_stale_retains_old_floor(self):
    setter = self.cold_boot()
    f = x.time_floor
    saved = f.load()
    self.assertIsNone(f.rtc_anchor(saved))
    f.save(saved, 2000785)
    self.assertEqual(f.rtc_anchor(saved), 2000785)
    self.assertIsNone(f.rtc_anchor(saved+1))
    f.SAVED.with_suffix(".rtc").write_bytes(b"damaged record")
    f.RTC.write_text("2001272")
    self.worker.sync(lambda: False, setter, self.log)
    self.assertEqual(self.wall.return_value, saved)
    self.assertTrue(self.worker.provisional())

  def test_rtc_no_clock_change_after_vehicle_starts(self):
    setter = self.begin_rtc_boot()
    x.ONROAD.write_bytes(b"1")
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_not_called()
    self.assertFalse(self.worker.provisional())
    self.assertIsNone(x.startup_clock())

  def test_rtc_cannot_override_ntp_during_sampling(self):
    setter = self.begin_rtc_boot()
    self.valid.return_value = True
    self.wall.return_value = 1797931685
    x.NTP_SYNC.touch()
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_not_called()
    self.assertFalse(self.worker.provisional())
    self.assertEqual(x.startup_clock()(), self.wall.return_value)

  def test_cold_boot_floor_alone_not_a_fix_or_utc(self):
    setter = self.cold_boot()
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_called_once()
    self.assertEqual(self.wall.return_value, NOW - 86400)
    self.assertTrue(self.worker.provisional())
    self.assertFalse(self.worker.clock_ok())
    self.assertIsNone(x.startup_clock())
    self.assertFalse(x.CLOCK_REF.exists())
    self.assertEqual(self.worker.last_clock, (False, False))
    self.worker = x.Assistance()  # timed can restart independently
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_called_once()
    self.assertTrue(self.worker.provisional())
    rx = self.receiver()
    rx.setup_quectel(Mock())
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_native_ntp_supersedes_floor_and_persists(self):
    setter = self.cold_boot()
    self.worker.sync(lambda: False, setter, self.log)
    x.NTP_SYNC.touch()
    self.wall.return_value = NOW
    with patch.object(x, "network_utc") as net:
      self.worker.sync(lambda: True, setter, self.log)
      net.assert_not_called()
    setter.assert_called_once()
    self.assertFalse(self.worker.provisional())
    self.assertEqual(x.time_floor.load(), NOW)
    self.assertEqual(x.startup_clock()(), NOW)
    self.assertEqual(self.worker.last_clock, (True, True))

  def test_parked_restore_followed_by_onroad_network_probe(self):
    setter = self.cold_boot()
    self.worker.sync(lambda: False, setter, self.log)
    x.ONROAD.write_bytes(b"1")
    x.OFFROAD.write_bytes(b"0")
    with patch.object(x, "network_utc", return_value=NOW):
      self.worker.sync(lambda: True, setter, self.log)
    setter.assert_called_once()
    self.assertEqual(self.wall.return_value, NOW - 86400)
    self.assertTrue(self.worker.provisional())
    self.assertFalse(self.worker.clock_ok())
    self.assertEqual(x.startup_clock()(), NOW)
    self.assertEqual(x.time_floor.load(), NOW - 86400)

  def test_storage_error_does_not_prevent_ntp_or_gps_start(self):
    setter = self.cold_boot()
    with patch.object(x.time_floor, "load", side_effect=PermissionError):
      self.worker.sync(lambda: False, setter, self.log)
    setter.assert_not_called()
    self.valid.return_value = True
    self.wall.return_value = NOW
    x.NTP_SYNC.touch()
    with patch.object(x.time_floor, "save", side_effect=OSError):
      self.worker.sync(lambda: False, setter, self.log)
    self.assertTrue(self.worker.clock_ok())
    self.assertEqual(x.startup_clock()(), NOW)
    self.receiver().setup_quectel(Mock())
    self.assertIn("AT+QGPS=1", self.port.writes)

  def test_ntp_arrives_while_curl_runs(self):
    setter = self.cold_boot()

    def ntp(*args):
      self.wall.return_value = NOW
      x.NTP_SYNC.touch()
      return NOW - 100

    with patch.object(x, "network_utc", side_effect=ntp):
      self.worker.sync(lambda: True, setter, self.log)
      self.worker.sync(lambda: True, setter, self.log)
    setter.assert_called_once()
    self.assertEqual(self.wall.return_value, NOW)
    self.assertEqual(x.time_floor.load(), NOW)

  def test_https_can_correct_provisional_date_while_parked(self):
    setter = self.cold_boot()
    with patch.object(x.subprocess, "run", return_value=clock_reply()) as net:
      self.worker.sync(lambda: True, setter, self.log)
      self.worker.sync(lambda: True, setter, self.log)
    self.assertEqual(net.call_count, 2)
    self.assertEqual(setter.call_count, 2)
    self.assertEqual(self.wall.return_value, NOW)
    self.assertFalse(self.worker.provisional())
    self.assertEqual(x.time_floor.load(), NOW)

  def test_restore_needs_two_stable_parked_flags_and_early_boot(self):
    setter = self.cold_boot()
    for key in (x.OFFROAD, x.ONROAD):
      original = key.read_bytes()
      key.unlink()
      x.Assistance().sync(lambda: False, setter, self.log)
      key.write_bytes(original)
    x.ONROAD.write_bytes(b"1")
    x.Assistance().sync(lambda: False, setter, self.log)
    x.ONROAD.write_bytes(b"0")
    with patch.object(x, "parked_for_clock", side_effect=[True, False]):
      x.Assistance().sync(lambda: False, setter, self.log)
    self.mono.return_value = 180.
    x.Assistance().sync(lambda: False, setter, self.log)
    self.assertFalse(x.time_floor.pending())
    setter.assert_not_called()

  def test_valid_clock_and_nearby_date_never_overwritten(self):
    setter = self.cold_boot()
    self.valid.return_value = True
    self.worker.sync(lambda: False, setter, self.log)
    self.valid.return_value = False
    for value in (NOW, NOW - 86405):
      self.wall.return_value = value
      x.Assistance().sync(lambda: False, setter, self.log)
    setter.assert_not_called()

  def test_no_unverified_time_written_or_restored_from_bad_file(self):
    setter = self.cold_boot()
    path = x.time_floor.SAVED
    path.write_bytes(b"1797750300 damaged")
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_not_called()
    self.assertFalse(self.worker.provisional())
    self.assertIsNone(x.time_floor.load())
    self.valid.return_value = True
    self.worker.sync(lambda: False, setter, self.log)
    self.assertEqual(path.read_bytes(), b"1797750300 damaged")
    for bad in (0, 3000000000):
      with self.assertRaises(ValueError):
        x.time_floor.save(bad)
    self.assertEqual(path.read_bytes(), b"1797750300 damaged")

  def test_checkpoint_writes_limited_and_immediate_on_park(self):
    x.OFFROAD.write_bytes(b"0")
    self.worker.confirm_time(NOW)
    with patch.object(x.time_floor, "save", wraps=x.time_floor.save) as save:
      for elapsed in (0, 30, 60, 300, 899, 900):
        self.mono.return_value = 20 + elapsed
        self.wall.return_value = NOW + elapsed
        self.worker.sync(lambda: False, None, self.log)
      self.assertEqual(save.call_count, 2)
      x.OFFROAD.write_bytes(b"1")
      self.worker.sync(lambda: False, None, self.log)
      self.assertEqual(save.call_count, 3)
    self.assertEqual(x.time_floor.load(), NOW+900)
    self.assertEqual(x.time_floor.SAVED.stat().st_mode & 0o077, 0)
    with patch.object(x.time_floor.os, "replace", side_effect=OSError):
      with self.assertRaises(OSError):
        x.time_floor.save(NOW+901)
    self.assertEqual(x.time_floor.load(), NOW+900)

  def test_error_details_use_only_known_fields(self):
    self.port.commands["AT+QGPS?"] = ["+CME ERROR: 516"]
    with self.assertRaises(x.XtraError) as error:
      x.prepare(self.port, (NOW-123, BODY), lambda: True)
    self.assertIn("AT+QGPS?: modem rejected command CME=516", x.diagnostic(error.exception))
    with self.assertRaises(x.XtraError) as error:
      x.validity(['+QGPSXTRADATA: 90,"untrusted"'], NOW)
    self.assertIn("invalid timestamp", x.diagnostic(error.exception))
    self.assertNotIn("untrusted", x.diagnostic(error.exception))
    self.assertNotIn("private", x.diagnostic(ValueError("private")))

  def test_prestart_status_only_without_clock_or_cache(self):
    self.port.validity = GOOD
    self.assertEqual(x.before_start(self.log), (False, None))
    self.assertIn("remaining_s=unknown", str(self.log.info.call_args_list))
    x.NTP_SYNC.touch()
    self.assertEqual(x.before_start(self.log), (False, NOW))
    self.assertIn("remaining_s=86100", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes, ["AT+QGPSXTRADATA?"] * 2)

  def test_verified_during_probe_can_preload(self):
    x.save_cache(x.CACHE, NOW-300, BODY)
    def probe(ready, action, **kwargs):
      if kwargs.get("probe"):
        x.NTP_SYNC.touch()
      return action(self.port)
    with patch.object(x, "_with_modem", side_effect=probe):
      self.assertEqual(x.before_start(self.log), (True, None))
    self.assertIn("prestart readback expires=", str(self.log.info.call_args_list))
    self.assertIn("remaining_s=86100", str(self.log.info.call_args_list))

  def test_busy_probe_cannot_prevent_native_start(self):
    rx = self.receiver()
    with patch.object(x, "_with_modem", side_effect=BlockingIOError):
      rx.setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertIn("status unavailable", str(self.log.warning.call_args_list))

  def test_prestart_never_downloads_or_injects_untrusted_data(self):
    with patch.object(x, "download") as download, patch.object(x, "load_modem") as load:
      x.save_cache(x.CACHE, NOW-300, BODY)
      self.assertEqual(x.before_start(self.log), (False, None))
      x.NTP_SYNC.touch()
      x.save_cache(x.CACHE, NOW-24*x.HOUR, BODY)
      x.before_start(self.log)
      x.CACHE.write_bytes(b"bad cache")
      x.before_start(self.log)
      download.assert_not_called()
      load.assert_not_called()

  def test_prestart_verified_utc_without_system_sync(self):
    x.remember_clock(NOW)
    self.wall.return_value = NOW-23484025
    self.valid.return_value = False
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "load_modem", side_effect=lambda *a, **kw: x.prepare(self.port, *a, **kw)):
      self.assertEqual(x.before_start(self.log), (True, None))
    self.log.info.assert_called_with("EG25 XTRA: prestart loaded")
    utc = dt.datetime.fromtimestamp(NOW, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    self.assertIn(f'AT+QGPSXTRATIME=0,"{utc}",1,1,5000', self.port.writes)
    self.assertFalse(any(s.startswith(("AT+QGPS=", "AT+QGPSEND")) for s in self.port.writes))

  def test_skip_late_or_disabled_prestart(self):
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "load_modem", return_value="busy") as load:
      x.before_start(self.log)
      ready = load.call_args.args[1]
      self.assertTrue(ready())
      x.DISABLE.touch()
      self.assertFalse(ready())
      x.DISABLE.unlink()
      self.mono.return_value += 1.6
      self.assertFalse(ready())

  def track_for(self, seconds, position=None):
    for _ in range(seconds):
      self.mono.return_value += 1
      if position is not None:
        self.obs.position(position)
      self.obs.measurement(self.track)

  def test_sustained_tracking_then_invalid_500_then_fix(self):
    self.track_for(180)
    self.assertFalse(h.PENDING.exists())
    self.track_for(1)
    self.assertTrue(h.PENDING.exists())
    self.track_for(556, self.bad)
    self.assertEqual(self.obs.invalid_count, 556)
    self.log.warning.assert_called_once()
    self.track_for(2, self.good)
    self.assertTrue(h.PENDING.exists())
    self.track_for(1, self.good)
    self.assertFalse(h.PENDING.exists())
    self.assertTrue(self.obs.first_fix)
    self.assertFalse(self.bad.hasFix)

  def test_measurement_gaps_or_search_only_never_trigger(self):
    self.track_for(170)
    self.mono.return_value += 50
    self.track_for(20)
    self.track.sv[0].observationState.raw = 1
    self.track_for(200, self.bad)
    self.assertFalse(h.PENDING.exists())
    self.track.sv[0].observationState.raw = 5
    self.track_for(190, self.bad)
    self.assertTrue(h.PENDING.exists())
    self.assertIn("invalid position", self.log.warning.call_args.args[0])

  def test_offroad_only_recovery_no_active_engine_restart(self):
    self.worker.confirm_time(NOW)
    h.PENDING.touch()
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    with patch.object(x, "load_modem", side_effect=lambda *a, **kw: x.prepare(self.port, *a, **kw)) as load:
      self.worker.tick(x.is_offroad, lambda: False, self.log)
      load.assert_not_called()
      x.OFFROAD.write_bytes(b"1")
      self.worker.tick(x.is_offroad, lambda: False, self.log)
      self.assertTrue(h.PENDING.exists())
      self.assertFalse(any("=" in a for a in self.port.writes))
      self.port.commands["AT+QGPS?"] = ["+QGPS: 0", "OK"]
      self.mono.return_value += 11
      self.wall.return_value += 11
      self.worker.tick(x.is_offroad, lambda: False, self.log)
      self.assertFalse(h.PENDING.exists())
      self.assertTrue(self.port.writes[-1].startswith("AT+QGPSXTRATIME="))
      self.assertFalse(any(s.startswith(("AT+QGPS=", "AT+QGPSEND")) for s in self.port.writes))

  def test_busy_shutdown_gets_one_short_retry_and_rechecks_parking(self):
    self.worker.confirm_time(NOW)
    h.PENDING.touch()
    x.OFFROAD.write_bytes(b"1")
    with patch.object(x, "load_modem", side_effect=BlockingIOError) as load:
      for delta in (0, 4, 9, 10, 20, 85):
        self.mono.return_value = 20 + delta
        self.wall.return_value = NOW + delta
        self.worker.tick(x.is_offroad, lambda: False, self.log)
      self.assertEqual(load.call_count, 2)
      self.assertTrue(h.PENDING.exists())
      x.OFFROAD.write_bytes(b"0")
      self.assertFalse(load.call_args.args[1]())
      self.mono.return_value += 300
      self.wall.return_value += 300
      self.worker.tick(x.is_offroad, lambda: False, self.log)
      self.assertEqual(load.call_count, 2)

  def test_recovery_does_not_reinject_or_override_start(self):
    self.port.validity = GOOD
    self.assertEqual(x.prepare(self.port, (NOW-100, BODY), lambda: True, recover=True), "time refreshed")
    self.assertNotIn("data", self.port.writes)
    self.port = Port()
    def ready():
      return "AT+QGPSXTRADATA?" not in self.port.writes
    self.assertEqual(x.prepare(self.port, None, ready, recover=True), "skipped")
    self.assertFalse(any("=" in s for s in self.port.writes))

  def receiver(self):
    # Run the real native startup function with mock DIAG, IPC and AT layers.
    spec = importlib.util.spec_from_file_location("receiver_test", Path(__file__).with_name("qcomgpsd.py"))
    rx = importlib.util.module_from_spec(spec)
    self.device = Mock()
    self.device.get_device_type.return_value = "tizi"
    msg = Mock()
    self.enterContext(patch.dict(sys.modules, {
      "serial": NS(Serial=Mock()), "cereal": NS(messaging=msg, log=Mock()), "cereal.messaging": msg,
      "openpilot.common.gpio": Mock(), "openpilot.system.hardware.tici.pins": Mock(),
      "openpilot.common.swaglog": NS(cloudlog=self.log),
      "openpilot.common.utils": NS(retry=lambda **options: lambda f: f),
      "openpilot.system.hardware": NS(HARDWARE=self.device),
      "openpilot.system.qcomgpsd.xtra": x, "openpilot.system.qcomgpsd.modemdiag": Mock(),
    }))
    spec.loader.exec_module(rx)
    rx.at_cmd = Mock(side_effect=lambda cmd: self.port.writes.append(cmd) or "")
    rx.system_time_valid = self.valid
    rx.signal = Mock()
    return rx

  def test_shutdown_while_diag_is_pending_does_not_touch_receiver(self):
    rx = self.receiver()
    rx.wait_for_modem = Mock()
    rx.setup_quectel = Mock()
    rx.teardown_quectel = Mock()

    def stop_during_open(**kwargs):
      handlers = {c.args[0]: c.args[1] for c in rx.signal.signal.call_args_list}
      handlers[rx.signal.SIGTERM](rx.signal.SIGTERM, None)

    rx.ModemDiag.side_effect = stop_during_open
    with self.assertRaises(SystemExit) as stopped:
      rx.main()
    self.assertEqual(stopped.exception.code, 0)
    rx.ModemDiag.assert_called_once_with(startup_timeout=30., log=self.log)
    rx.setup_quectel.assert_not_called()
    rx.teardown_quectel.assert_not_called()
    rx.gpio_set.assert_not_called()
    rx.messaging.PubMaster.assert_not_called()

  def test_binary_position_reports_preserve_native_filters(self):
    rx = self.receiver()
    fmt, fields = parse_struct(position_report)
    def packet(source, week, quality):
      values = {"u_PosSource": source, "w_GpsWeekNumber": week, "q_FltVdop": quality,
                "u_FailureCode": 7 if quality == 500 else 0, "u_NumGpsSvsUsed": 6, "u_TotalGpsSvs": 11,
                "u_NumGloSvsUsed": 4, "u_TotalGloSvs": 8, "u_NumBdsSvsUsed": 1, "u_TotalBdsSvs": 2}
      payload = rx.pack(fmt, *(values.get(name, 0) for name in fields))
      size = len(payload) + 12
      return rx.DIAG_LOG_F, rx.pack("<BHHHQ", 0, size, size, rx.LOG_GNSS_POSITION_REPORT, 1) + payload

    inputs = [packet(1, 0xffff, 1), packet(0, 2400, 1), packet(2, 0xffff, 1),
              packet(2, 2400, 500), packet(2, 2400, 7)]
    rx.wait_for_modem = Mock()
    rx.setup_quectel = Mock()
    rx.messaging.new_message.side_effect = lambda *a, **kw: NS(gpsLocation=NS())
    rx.ModemDiag.return_value.recv.side_effect = inputs
    with patch.dict(sys.modules, {"openpilot.system.qcomgpsd.health": NS(GnssHealth=lambda log: self.obs)}):
      with self.assertRaises(StopIteration):
        rx.main()
    rx.ModemDiag.assert_called_once_with(startup_timeout=30., log=self.log)
    rx.setup_quectel.assert_called_once_with(rx.ModemDiag.return_value)
    sent = rx.messaging.PubMaster.return_value.send.call_args_list
    self.assertEqual([(c.args[0], c.args[1].gpsLocation.hasFix) for c in sent],
                     [("gpsLocation", False), ("gpsLocation", True)])
    self.assertEqual((self.obs.raw_count, self.obs.drop_source, self.obs.drop_week, self.obs.bad_week), (5, 2, 1, 2))
    self.assertEqual((self.obs.position_count, self.obs.invalid_count), (2, 1))
    fixes = [c.args[0] for c in self.log.info.call_args_list if "first fix boot=" in c.args[0]]
    self.assertEqual(len(fixes), 1)
    self.assertIn("pos=2 invalid=1 raw=5 drop_src=2 drop_week=1", fixes[0])
    self.assertIn("last_drop_src=0", fixes[0])
    self.assertIn("src=0:1,1:1,2:3,3:0,4:0,8:0,other:0", fixes[0])
    self.assertIn("failure_counts=0:4,7:1", fixes[0])
    self.assertIn("failure2_counts=0:2,7:1", fixes[0])
    self.assertIn("failure2=0 used2=6/4/1", fixes[0])
    self.obs.measurement(self.track)
    line = self.log.info.call_args.args[0]
    self.assertIn("raw=5 drop_src=2 drop_week=1 bad_week=2 last_src=2 last_week=2400", line)
    self.assertNotIn("latitude", line)

  def test_binary_receiver_clock_at_first_measurement_and_stale(self):
    rx = self.receiver()
    fmt, fields = parse_struct(oemdre_measurement_report)
    week, tow = divmod((NOW + 18 - 315964800) * 1000, 604800000)
    values = {"version": 2, "gps_week": week, "gps_milliseconds": tow + 125,
              "gps_clock_time_uncertainty": 37, "gps_clock_source": 3, "gps_leap_seconds": 18}
    payload = rx.pack(fmt, *(values.get(k, 0) for k in fields))
    size = len(payload) + 12
    frame = rx.pack("<BHHHQ", 0, size, size, rx.LOG_GNSS_OEMDRE_MEASUREMENT_REPORT, 1) + payload
    rx.wait_for_modem = Mock()
    rx.setup_quectel = Mock()
    rx.messaging.new_message.side_effect = lambda *a, **kw: NS(qcomGnss=NS(init=Mock(), drMeasurementReport=NS(init=Mock())))
    rx.ModemDiag.return_value.recv.side_effect = [(rx.DIAG_LOG_F, frame)]
    with patch.dict(sys.modules, {"openpilot.system.qcomgpsd.health": NS(GnssHealth=lambda log: self.obs)}):
      with self.assertRaises(StopIteration):
        rx.main()
    self.assertEqual(rx.messaging.PubMaster.return_value.send.call_args.args[0], "qcomGnss")
    self.obs.measurement(self.track)
    line = self.log.info.call_args.args[0]
    self.assertIn(f"rx_week={week} tow_ms={tow+125} unc_ms=37 clock_src=3 gps_minus_wall_ms=125", line)
    self.mono.return_value += 6
    self.assertIn("rx_clock=unavailable", self.obs.raw_summary())

  def test_unknown_clock_and_unknown_used_are_not_fix_data(self):
    self.obs.receiver_clock(NS(gpsWeek=65535, gpsMilliseconds=0, gpsClockTimeUncertaintyMs=0xffffffff,
                               gpsLeapSeconds=255, gpsLeapSecondsUncertainty=255, gpsClockSource=0))
    self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2450, "u_NumGpsSvsUsed": 255,
                           "u_NumGloSvsUsed": 10, "u_TotalGloSvs": 7})
    line = self.obs.raw_summary()
    self.assertIn("unc_ms=?", line)
    self.assertIn("gps_minus_wall_ms=?", line)
    self.assertIn("used2=?/?/?", line)
    self.assertFalse(self.obs.first_fix)

  def test_source2_snapshot_survives_filtered_positions(self):
    for i, source in enumerate([4, 8, 2, 3, 8, 9]):
      self.mono.return_value = 20. + i
      self.obs.raw_position({"u_PosSource": source, "w_GpsWeekNumber": 2450, "u_FailureCode": source,
                             "u_NumGpsSvsUsed": i, "u_NumGloSvsUsed": 1, "u_NumBdsSvsUsed": 0})
    line = self.obs.raw_summary()
    self.assertIn("src=0:0,1:0,2:1,3:1,4:1,8:2,other:1 first2_s=2.0", line)
    self.assertIn("failure=9 used=5/1/0", line)
    self.assertIn("failure2=2 used2=2/1/0 age2_s=3.0", line)

  def startup_with_time_replies(self, replies, *, current=True, on_retry=None):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    if current:
      self.port.validity = GOOD
    write = self.port.write
    attempts = []
    def send(data):
      if data.startswith(b"AT+QGPSXTRATIME="):
        cmd = data.decode().strip()
        attempts.append(cmd)
        self.port.commands[cmd] = [replies[len(attempts)-1]]
      return write(data)
    with patch.object(self.port, "write", side_effect=send), patch.object(x.time, "sleep", side_effect=on_retry) as sleep:
      rx.setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertEqual(attempts, [cmd for cmd in self.port.writes if cmd.startswith("AT+QGPSXTRATIME=")])
    self.assertLess(self.port.writes.index(attempts[0]), self.port.writes.index("AT+QGPS=1"))
    return attempts, sleep

  def test_current_xtra_time_reply_checked(self):
    attempts, sleep = self.startup_with_time_replies(["OK"])
    sleep.assert_not_called()
    self.assertEqual(len(attempts), 1)
    self.assertNotIn("data", self.port.writes)
    self.assertIn("prestart current", str(self.log.info.call_args_list))
    self.assertIn("time_inject=OK attempts=1", str(self.log.info.call_args_list))

  def test_time_rejected_then_accepted_without_restarting_gnss(self):
    attempts, sleep = self.startup_with_time_replies(["+CME ERROR: 516", "OK"])
    sleep.assert_called_once_with(.1)
    self.assertEqual(len(attempts), 2)
    records = str(self.log.info.call_args_list)
    self.assertIn("rejected AT+QGPSXTRATIME: modem rejected command CME=516", records)
    self.assertIn("time_inject=OK attempts=2", records)
    self.assertNotIn(attempts[0], records)

  def test_time_error_preload_has_no_unchecked_third_attempt(self):
    attempts, sleep = self.startup_with_time_replies(["ERROR", "ERROR"], current=False)
    sleep.assert_called_once_with(.1)
    self.assertEqual(len(attempts), 2)
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRADATA=") for cmd in self.port.writes))
    self.assertNotIn("time_inject=OK", str(self.log.info.call_args_list))

  def test_time_ack_and_failed_readback_do_not_send_time_again(self):
    self.port.verify = '+QGPSXTRADATA: 0,"1980/01/05,19:00:00"'
    attempts, sleep = self.startup_with_time_replies(["OK"], current=False)
    sleep.assert_not_called()
    self.assertEqual(len(attempts), 1)
    self.assertIn("no confirmed extension", str(self.log.warning.call_args_list))

  def test_time_reference_loss_cancels_retry(self):
    attempts, sleep = self.startup_with_time_replies(["ERROR"], on_retry=lambda _: x.NTP_SYNC.unlink())
    sleep.assert_called_once_with(.1)
    self.assertEqual(len(attempts), 1)
    self.assertIn("time_inject=skipped attempts=1", str(self.log.info.call_args_list))

  def test_preload_reference_loss_stops_retry_and_data_injection(self):
    attempts, _ = self.startup_with_time_replies(["ERROR"], current=False, on_retry=lambda _: x.NTP_SYNC.unlink())
    self.assertEqual(len(attempts), 1)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRADATA=") for cmd in self.port.writes))
    self.assertFalse(x.SENT.exists())

  def test_offroad_recovery_stops_if_vehicle_starts_during_retry(self):
    x.OFFROAD.write_bytes(b"1")
    self.port.validity = GOOD
    stamp = dt.datetime.fromtimestamp(NOW, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    cmd = f'AT+QGPSXTRATIME=0,"{stamp}",1,1,5000'
    self.port.commands[cmd] = ["ERROR"]
    with patch.object(x.time, "sleep", side_effect=lambda _: x.OFFROAD.write_bytes(b"0")):
      result = x.prepare(self.port, None, x.is_offroad, recover=True, log=self.log, phase="recovery")
    self.assertEqual(result, "skipped")
    self.assertEqual(self.port.writes.count(cmd), 1)
    self.assertFalse(any(cmd.startswith(("AT+QGPS=", "AT+QGPSEND")) for cmd in self.port.writes))

  def test_standalone_time_port_busy_never_blocks_receiver(self):
    rx = self.receiver()
    with patch.object(x, "before_start", return_value=(False, NOW)), patch.object(x, "_with_modem", side_effect=BlockingIOError):
      rx.setup_quectel(Mock())
    self.assertIn("time_inject=busy attempts=0", str(self.log.info.call_args_list))
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_time_unknown_delivery_not_retried(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    self.port.validity = GOOD
    read = self.port.read_until
    def reply_or_timeout(*args):
      if self.port.writes[-1].startswith("AT+QGPSXTRATIME="):
        self.mono.return_value += .15
        return b""
      return read(*args)
    with patch.object(self.port, "read_until", side_effect=reply_or_timeout):
      rx.setup_quectel(Mock())
    self.assertEqual(sum(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes), 1)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertIn("unconfirmed error=TimeoutError", str(self.log.info.call_args_list))

  def test_real_startup_preloads_once_then_starts(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "load_modem", side_effect=lambda *a, **kw: x.prepare(self.port, *a, **kw)):
      rx.setup_quectel(Mock())
    commands = self.port.writes
    self.assertEqual(sum(cmd.startswith("AT+QGPSXTRATIME=") for cmd in commands), 1)
    self.assertLess(commands.index(f'AT+QGPSXTRADATA="{x.RAM}"'), commands.index("AT+QGPS=1"))
    self.assertEqual(commands.count("AT+QGPS=1"), 1)

  def test_real_startup_fail_open(self):
    rx = self.receiver()
    with patch.object(x, "before_start", side_effect=TimeoutError):
      rx.setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertEqual(rx.signal.pthread_sigmask.call_count, 2)
    broken = Mock()
    broken.position.side_effect = ValueError("observer")
    self.assertIsNone(rx.observe(broken, "position", self.good))
    self.assertTrue(self.good.hasFix)

  def test_native_startup_without_optional_feature(self):
    rx = self.receiver()
    with patch.object(x, "before_start") as hook:
      self.device.get_device_type.return_value = "mici"
      rx.setup_quectel(Mock())
      self.device.get_device_type.return_value = "tizi"
      with patch.object(rx.os.path, "exists", return_value=True):
        rx.setup_quectel(Mock())
      hook.assert_not_called()
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 2)
