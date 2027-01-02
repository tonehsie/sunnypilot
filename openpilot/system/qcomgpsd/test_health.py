"""No modem, network, wall-clock adjustments or device parameters are touched."""
import datetime as dt
import importlib.util
import json
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from openpilot.system.qcomgpsd import compare_fixes, health as h, xtra as x
from openpilot.system.qcomgpsd.structs import oemdre_measurement_report, parse_struct, position_report
from openpilot.system.qcomgpsd.test_xtra import BODY, CURRENT, EPOCH, GOOD, NOW, ROLLED, Port, reply


def clock_reply(data=None, code=0, stderr=b""):
  return NS(stdout=reply() if data is None else data, returncode=code, stderr=stderr)


class TestEG25(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for name in ("CACHE", "SENT", "DISABLE", "OFFROAD", "NTP_SYNC", "CLOCK_REF", "PENDING"):
      self.enterContext(patch.object(x, name, root / name))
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
    self.log = Mock()
    self.worker = x.Assistance()
    self.port = Port()
    self.enterContext(patch.object(h, "start_observer"))
    self.obs = h.GnssHealth(self.log)
    self.track = NS(source="gps", sv=[NS(observationState=NS(raw=5), carrierNoise=3950)])
    self.bad = NS(hasFix=False, verticalAccuracy=500.)
    self.good = NS(hasFix=True, verticalAccuracy=6.)

  def parked_tick(self, seconds):
    self.mono.return_value += seconds
    self.wall.return_value += seconds
    self.worker.tick(x.parked_for_clock, lambda: False, self.log)

  def queue_upload(self, body=BODY):
    x.OFFROAD.write_bytes(b"1")
    self.worker.confirm_time(NOW)
    x.save_cache(x.CACHE, NOW-300, body)
    self.parked_tick(0)
    self.assertIsNotNone(x.pending_receipt())
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_deferred_rejected_busy_twice_then_epoch_and_valid(self):
    self.queue_upload()
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 3)
    initial = self.port.writes.copy()
    self.parked_tick(.5)
    self.assertEqual(self.port.writes, initial)
    self.port.validity = "ERROR"
    self.parked_tick(.5)
    self.assertEqual(x.pending_receipt().step, 1)
    with patch.object(x, "_with_modem", side_effect=BlockingIOError) as busy:
      self.parked_tick(1)
      self.parked_tick(.5)
      self.assertEqual(busy.call_count, 1)
      self.parked_tick(.5)
      self.parked_tick(1)
      self.assertEqual(busy.call_count, 2)
      self.assertEqual(x.pending_receipt().step, 1)
    self.port.validity = '+QGPSXTRADATA: 10080,"1980/01/05,19:00:00"'
    self.parked_tick(1)
    self.assertIsNone(x._confirmed_record())
    self.assertEqual(x.pending_receipt().step, 2)
    self.assertIn("invalid_epoch", str(self.log.info.call_args_list))
    self.port.validity = ROLLED
    self.parked_tick(5)
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(x.read_confirmed(NOW+10).data, BODY)
    self.assertIn("deferred confirmed step=3", str(self.log.info.call_args_list))
    self.assertTrue(all(cmd.endswith("?") or cmd == "AT+CGMM" for cmd in self.port.writes[len(initial):]))
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 6)

  def test_parked_ack_is_observed_at_one_or_two_seconds_without_reupload(self):
    self.queue_upload()
    self.port.validity = "ERROR"
    self.parked_tick(1)
    self.assertIsNone(x._confirmed_record())
    self.worker = x.Assistance()
    self.worker.confirm_time(NOW+1)
    self.port.validity = GOOD
    self.parked_tick(.99)
    self.assertIsNone(x._confirmed_record())
    self.parked_tick(.01)
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(x.read_confirmed(NOW+2).data, BODY)
    self.assertFalse(x.SENT.with_suffix(".recent").exists())
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertIn("age_ms=1000", str(self.log.info.call_args_list))
    self.assertIn("age_ms=2000", str(self.log.info.call_args_list))

  def test_unknown_parked_delivery_does_not_trigger_a_fast_retry(self):
    self.queue_upload()
    with patch.object(self.port, "readline", side_effect=TimeoutError):
      self.parked_tick(1)
    after = self.port.writes.copy()
    self.parked_tick(1)
    self.assertEqual(self.port.writes, after)
    self.assertIsNone(x._confirmed_record())
    self.parked_tick(4)
    self.assertEqual(x.read_confirmed(NOW+6).data, BODY)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_six_failed_checks_preserve_previous_bytes_and_do_not_resend(self):
    old = x.Confirmed(NOW-600, BODY, x.Window(NOW-600, NOW+4500))
    self.assertTrue(x.confirm_cache(old, NOW, self.log))
    path = x.CACHE.with_suffix(".confirmed")
    original = path.read_bytes()
    self.queue_upload(BODY[:-1]+b"Z")
    self.port.validity = '+QGPSXTRADATA: 10080,"1980/01/05,19:00:00"'
    for i, delay in enumerate((1, 1, 5, 15, 30, 60)):
      self.parked_tick(delay-1)
      self.assertEqual(x.pending_receipt().step, i)
      self.parked_tick(1)
      self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 4+i)
      self.assertEqual(path.read_bytes(), original)
    self.assertIsNone(x.pending_receipt())
    self.assertIn("deferred exhausted", str(self.log.warning.call_args_list))
    self.parked_tick(301)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_deferred_confirm_only_acknowledged_bytes(self):
    self.queue_upload()
    x.save_cache(x.CACHE, NOW-100, BODY[:-1]+b"Z")
    self.parked_tick(2)
    self.assertEqual(x.read_confirmed(NOW+2).data, BODY)
    self.assertEqual(x.read_cache(x.CACHE, NOW+2)[1], BODY[:-1]+b"Z")

  def test_deferred_stops_onroad_or_when_receiver_is_active(self):
    self.queue_upload()
    initial = self.port.writes.copy()
    x.OFFROAD.write_bytes(b"0")
    self.parked_tick(2)
    self.assertEqual(self.port.writes, initial)
    x.OFFROAD.write_bytes(b"1")
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    self.parked_tick(1)
    self.assertEqual(self.port.writes[len(initial):], ["AT+CGMM", "AT+QGPS?"])
    self.assertEqual(x.pending_receipt().step, 0)
    self.port.commands["AT+QGPS?"] = ["+QGPS: 0", "OK"]
    self.parked_tick(10)
    self.assertIsNotNone(x.read_confirmed(NOW+13))
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_vehicle_starts_during_readback_cancels_confirmation(self):
    self.queue_upload()
    write = self.port.write
    def start(data):
      if data == b"AT+QGPSXTRADATA?\r":
        x.OFFROAD.write_bytes(b"0")
      return write(data)
    with patch.object(self.port, "write", side_effect=start):
      self.parked_tick(2)
    self.assertIsNone(x._confirmed_record())
    self.assertEqual(x.pending_receipt().step, 0)
    self.assertEqual(self.port.writes[-1], "AT+QGPSXTRADATA?")

  def test_deferred_ignores_clock_jump_even_after_resync(self):
    self.queue_upload()
    initial = self.port.writes.copy()
    self.wall.return_value += 120
    self.worker.confirm_time(self.wall.return_value)
    self.parked_tick(2)
    self.assertEqual(self.port.writes, initial)
    self.assertIsNone(x._confirmed_record())

  def test_tampered_expired_or_unrelated_receipt_cannot_prove_cache(self):
    self.queue_upload()
    path = x.SENT.with_suffix(".pending")
    data = path.read_bytes()
    path.write_bytes(data[:-1] + b"Z")
    self.assertIsNone(x.pending_receipt())
    path.write_bytes(data)
    sent = x.SENT.read_bytes()
    x.SENT.write_bytes(b"different")
    self.assertIsNone(x.pending_receipt())
    x.SENT.write_bytes(sent)
    self.assertIsNotNone(x.pending_receipt())
    self.parked_tick(x.RECEIPT_TTL)
    self.assertIsNone(x.pending_receipt())
    self.assertIsNone(x._confirmed_record())
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_deferred_replay_requires_exact_original_window(self):
    old = x.Confirmed(NOW-300, BODY, x.Window(NOW-300, NOW+4500))
    x.confirm_cache(old, NOW, self.log)
    self.queue_upload()
    self.assertEqual(x.pending_receipt().replay, 1)
    self.parked_tick(2)
    self.assertIn("replay_mismatch", str(self.log.info.call_args_list))
    self.assertEqual(x._confirmed_record(), old)
    self.assertEqual(x.pending_receipt().step, 1)

  def test_lock_busy_before_upload_has_separate_capped_backoff(self):
    x.OFFROAD.write_bytes(b"1")
    self.worker.confirm_time(NOW)
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "_with_modem", side_effect=BlockingIOError) as lock:
      for i, delay in enumerate((0, 1, 2, 4, 8, 15, 15)):
        self.parked_tick(delay)
        self.assertEqual(lock.call_count, i+1)
        self.assertFalse(self.port.writes)
    self.parked_tick(15)
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertEqual(self.worker.lock_misses, 0)

  def test_worker_restart_resumes_step_but_reboot_cannot_adopt_status(self):
    self.queue_upload()
    self.port.validity = "ERROR"
    self.parked_tick(1)
    self.parked_tick(1)
    self.worker = x.Assistance()
    self.worker.confirm_time(NOW+2)
    self.port.validity = GOOD
    self.parked_tick(4)
    self.assertEqual(x.pending_receipt().step, 2)
    self.parked_tick(1)
    self.assertIsNotNone(x.read_confirmed(NOW+7))
    self.assertEqual(self.port.writes.count("data"), 1)
    # Model a device reboot: /dev/shm is cleared; persistent downloads and
    # verified files survive. A current modem window is not proof of a new file.
    x.SENT.unlink()
    old = x._confirmed_record()
    x.save_cache(x.CACHE, NOW-20, BODY[:-1]+b"Z")
    self.worker = x.Assistance()
    self.worker.confirm_time(NOW+7)
    self.parked_tick(1)
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(x._confirmed_record(), old)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_pending_start_skips_changed_download_without_waiting(self):
    self.queue_upload()
    item = x.pending_receipt()
    self.port = Port()
    with patch.object(x.time, "sleep") as wait:
      result = x.prepare(self.port, (NOW, BODY[:-1]+b"Z"), lambda: True, starting=True)
    wait.assert_not_called()
    self.assertEqual(result, "time only")
    self.assertNotIn("data", self.port.writes)
    self.assertEqual(x.pending_receipt(), item)

  def test_no_promotion_if_receipt_changes_during_query(self):
    self.queue_upload()
    write = self.port.write
    def stale(data):
      if data == b"AT+QGPSXTRADATA?\r":
        x.SENT.with_suffix(".pending").unlink()
      return write(data)
    with patch.object(self.port, "write", side_effect=stale):
      self.parked_tick(2)
    self.assertIsNone(x._confirmed_record())
    self.assertIsNone(x.pending_receipt())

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

  def test_time_bounds_are_utc_even_for_non_utc_display(self):
    minimum = dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp()
    maximum = x.time_floor.MAX_DATE.replace(tzinfo=dt.UTC).timestamp()
    self.assertFalse(x.time_floor.in_range(minimum))
    self.assertTrue(x.time_floor.in_range(minimum + 1))
    self.assertTrue(x.time_floor.in_range(maximum - 1))
    self.assertFalse(x.time_floor.in_range(maximum))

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

  def qualified_boot(self, error=1, *, gap=104, spans=1):
    setter = self.cold_boot()
    f = x.time_floor
    for i in range(spans, -1, -1):
      f.save(NOW - i * 900, 2000000 - i * (900 - error))
    f.RTC.write_text(str(2000000 + gap - 2))
    self.worker.sync(lambda: False, setter, self.log)
    self.mono.return_value += 2
    f.RTC.write_text(str(2000000 + gap))
    self.worker.sync(lambda: False, setter, self.log)
    self.mono.return_value += 28
    self.wall.return_value += 28
    f.RTC.write_text(str(2000000 + gap + 28))
    return setter

  def test_overnight_gap_47732_accepts_legacy_checked_anchor(self):
    f = x.time_floor
    setter = self.cold_boot()
    f.save(NOW, 2000000)
    f._write_record(f.SAVED.with_suffix(".rtc"), f"{NOW}:2000000:checked".encode())
    for gap in (47730, 47732):
      f.RTC.write_text(str(2000000 + gap))
      self.worker.sync(lambda: False, setter, self.log)
      self.mono.return_value += 2
    self.assertIn("receiver hint eligible=True tier_h=24 gap_s=47732", str(self.log.info.call_args_list))
    self.assertIsNone(f.receiver_hint(24, NOW+47734))  # needs four ticks
    f.RTC.write_text("2047754")
    self.assertEqual(f.receiver_hint(44, NOW+47754), NOW+47754)
    self.assertFalse(self.worker.clock_ok())

  def test_tier_cutoffs_rechecked_at_transmission(self):
    f = x.time_floor
    for hours, checks in [(12, 1), (24, 1), (48, 2), (72, 3)]:
      for delta in (0, 1):
        with self.subTest(hours=hours, delta=delta):
          f.PROVISIONAL.unlink(missing_ok=True)
          self.worker = x.Assistance()
          self.mono.return_value = 20.
          self.qualified_boot(gap=hours * 3600 - 28 + delta, spans=checks)
          hint = f.receiver_hint(50., self.wall())
          self.assertEqual(hint is not None, delta == 0 or hours == 12)

  def test_long_gap_needs_consecutive_tight_checks(self):
    self.qualified_boot(error=2, gap=25 * 3600, spans=3)
    self.assertIsNone(x.time_floor.receiver_hint(self.mono(), self.wall()))
    self.receiver().setup_quectel(Mock())
    self.assertFalse(any("XTRATIME=" in cmd for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_parking_checkpoint_preserves_but_cannot_inflate_history(self):
    f = x.time_floor
    for seconds in (0, 900, 1800, 1810, 1820):
      f.save(NOW+seconds, 2000000+seconds)
    self.assertEqual(f._anchor(NOW+1820), (2001820, True, 2))
    f.save(NOW+2720, 2002722)
    self.assertEqual(f._anchor(NOW+2720), (2002722, True, 0))
    f.save(NOW+3620, 1)
    self.assertIsNone(f.rtc_anchor(NOW+3620, checked=True))

  def seed_confirmed(self):
    self.port.verify = ROLLED
    self.assertEqual(x.prepare(self.port, (NOW-300, BODY), lambda: True), "loaded")
    self.assertIsNotNone(x.read_confirmed(NOW))
    x.SENT.unlink()  # /dev/shm is lost across power cycles
    self.port = Port()
    self.port.verify = CURRENT

  def reset_boot(self, anchor=478855):
    self.seed_confirmed()
    setter = self.cold_boot()
    x.time_floor.save(NOW, anchor)
    self.mono.return_value = 5.5
    x.time_floor.RTC.write_text("11")
    self.worker.sync(lambda: False, setter, self.log)
    self.assertIn("RTC rollback", str(self.log.warning.call_args_list))
    self.mono.return_value = 18.
    self.wall.return_value += 12.5
    x.time_floor.RTC.write_text("23")
    x.OFFROAD.write_bytes(b"0")
    self.assertTrue(self.worker.provisional())
    self.assertIsNone(x.startup_clock())
    return setter

  def cell_time(self, gap=47445, age=6, zone="+32"):
    for mode, stamp, suffix in ((0, NOW+gap-age, "+32"), (1, NOW+gap, zone)):
      value = dt.datetime.fromtimestamp(stamp, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
      self.port.commands[f"AT+QLTS={mode}"] = [f'+QLTS: "{value}{suffix},0"', "OK"]

  def test_reset_last_site_handoff_uses_only_published_utc(self):
    setter = self.reset_boot()
    checking = x.CLOCK_REF.with_suffix(".checking")
    x.time_floor._write_record(checking, b"17.10")

    def advance(delay):
      self.mono.return_value += delay
      if self.mono.return_value >= 18.1:
        x.remember_clock(NOW+47445)
        checking.unlink()

    with patch.object(x.time, "sleep", side_effect=advance), patch.object(x.subprocess, "run") as net:
      self.receiver().setup_quectel(Mock())
    net.assert_not_called()
    setter.assert_called_once()
    self.assertEqual(x.take_startup_summary()[:3], ("verified", "OK", "reloaded"))
    self.assertIn("wait_ms=100 ", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes.count("AT+QLTS=0"), 1)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_reset_no_time_or_expired_signal_never_holds_the_receiver(self):
    self.reset_boot()
    checking = x.CLOCK_REF.with_suffix(".checking")
    rx = self.receiver()
    for stamp in (None, b"bad", b"19", b"15.99", b"17.5"):
      with self.subTest(stamp=stamp), patch.object(x.time, "sleep") as wait:
        self.mono.return_value = 18.
        self.port = Port()
        if stamp:
          x.time_floor._write_record(checking, stamp)
        rx.setup_quectel(Mock())
        self.assertEqual(x.take_startup_summary()[:3], ("none", "no_time", "skipped"))
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
        self.assertFalse(any(s.startswith(("AT+QGPSXTRATIME=", "AT+QFUPL=")) for s in self.port.writes))
        self.assertAlmostEqual(sum(c.args[0] for c in wait.call_args_list), .25 if stamp == b"17.5" else 0)

  def test_checking_marker_is_not_a_clock_and_is_removed_after_failed_verification(self):
    checking = x.CLOCK_REF.with_suffix(".checking")
    self.valid.return_value = False
    def request(*args, **kwargs):
      if checking.exists():
        self.assertIsNone(x.startup_clock())
        return clock_reply(code=28)
      return clock_reply()

    with patch.object(x.subprocess, "run", side_effect=request) as net:
      self.worker.sync(lambda: True, None, self.log)
    self.assertEqual(net.call_count, 2)
    self.assertFalse(checking.exists())
    self.assertIsNone(x.startup_clock())

  def test_2a57_cold_reset_receiver_only_without_wifi(self):
    setter = self.reset_boot()
    self.cell_time()
    f = x.time_floor
    paths = (f.SAVED, f.SAVED.with_suffix(".rtc"), f.PROVISIONAL, f.RTC, x.CACHE.with_suffix(".confirmed"))
    before = [p.read_bytes() for p in paths]
    with patch.object(x, "best_cache") as raw, patch.object(x.subprocess, "run") as net, patch.object(x.time, "sleep") as sleep:
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("cell_hint", "OK", "cell_reloaded", "cell_empty_24h"))
    raw.assert_not_called()
    net.assert_not_called()
    sleep.assert_not_called()
    setter.assert_called_once()  # Only the original date floor.
    self.assertEqual([p.read_bytes() for p in paths], before)
    self.assertFalse(self.worker.clock_ok())
    self.assertIsNone(x.startup_clock())
    cmds = self.port.writes
    times = [s for s in cmds if s.startswith("AT+QGPSXTRATIME=")]
    self.assertEqual(times, ['AT+QGPSXTRATIME=0,"2026/12/20,20:15:45",1,0,5000'])
    self.assertEqual(cmds[:4], ["AT+QGPS?", 'AT+QGPSCFG="dpoenable",0', 'AT+QGPSCFG="autogps",0', "AT+QGPSXTRADATA?"])
    self.assertEqual(cmds[cmds.index(times[0])+1:cmds.index("data")].count("AT+QGPSXTRADATA?"), 2)
    self.assertEqual(cmds.count("data"), 1)
    self.assertEqual(cmds.count("AT+QGPS=1"), 1)
    self.assertLess(cmds.index("data"), cmds.index("AT+QGPS=1"))
    self.assertNotIn("AT+QGPSEND", cmds)
    self.assertEqual(self.start_assistance(), "skipped")
    self.assertEqual(cmds.count("AT+QLTS=0"), 1)
    self.assertEqual(cmds.count(times[0]), 1)

  def test_cell_empty_rejected_stale_inconsistent_or_outside_boot(self):
    self.reset_boot()
    for lines in (['+QLTS: ""', "OK"], ["ERROR"], ["+CME ERROR: 50"]):
      self.port.commands["AT+QLTS=0"] = lines
      self.assertEqual(self.start_assistance(), "skipped")
      self.assertNotIn("AT+QLTS=1", self.port.writes)
    for options in ({"age": 0}, {"age": -1}, {"age": 17}, {"zone": "-32"}, {"gap": 5}, {"gap": 72*3600+1}):
      with self.subTest(options=options):
        self.cell_time(**options)
        self.assertEqual(self.start_assistance(), "skipped")
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes))
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())

  def test_cell_time_only_for_no_proof_older_or_nonempty(self):
    self.reset_boot()
    x.save_cache(x.CACHE, NOW+47444, BODY)
    for gap, window, reason in ((86401, None, "cell_over_24h"), (47445, EPOCH, "cell_no_empty_pair"),
                                (47445, None, "cell_no_valid_proof")):
      self.cell_time(gap=gap)
      if window:
        self.port.validity = window
      if reason == "cell_no_valid_proof":
        x.CACHE.with_suffix(".confirmed").unlink()
      x.assist_start(self.log, lambda: False)
      self.assertEqual(x.take_startup_summary()[:4], ("cell_hint", "OK", "time_only", reason))
      self.assertNotIn("data", self.port.writes)
      x.time_floor.PROVISIONAL.with_suffix(".hint-used").unlink()
      self.port = Port()

  def test_cell_probe_timeout_never_blocks_native_or_retries(self):
    self.reset_boot()
    self.cell_time()
    read = self.port.readline

    def timeout():
      if self.port.writes[-1] == "AT+QLTS=1":
        raise TimeoutError
      return read()

    with patch.object(self.port, "readline", side_effect=timeout):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[-1]["timeout_at"], "qlts_1")
    self.assertEqual(self.port.writes[-3:], ["AT+QLTS=1", 'AT+QGPSCFG="outport","usbnmea"', "AT+QGPS=1"])

  def test_cell_handoff_before_write_and_no_write_while_active(self):
    self.reset_boot()
    self.cell_time()
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    self.assertEqual(self.start_assistance(), "active")
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())
    self.port.commands["AT+QGPS?"] = ["+QGPS: 0", "OK"]
    write = self.port.write

    def verified(data):
      if data.startswith(b"AT+QLTS=0"):
        x.remember_clock(NOW + 47445)
      return write(data)

    with patch.object(self.port, "write", side_effect=verified):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:3], ("verified", "OK", "reloaded"))
    self.assertEqual(self.port.writes.count("AT+QLTS=1"), 1)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_cell_probe_does_not_start_second_query_without_time_budget(self):
    self.reset_boot()
    self.cell_time()
    write = self.port.write

    def slow(data):
      if data.startswith(b"AT+QLTS=0"):
        self.mono.return_value += .36
      return write(data)

    with patch.object(self.port, "write", side_effect=slow):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("none", "no_time", "skipped", "reset_cell_unavailable"))
    self.assertNotIn("AT+QLTS=1", self.port.writes)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_cell_hint_does_not_overwrite_window_revealed_by_time(self):
    self.reset_boot()
    self.cell_time()
    write = self.port.write

    def reveal(data):
      if data.startswith(b"AT+QGPSXTRATIME="):
        self.port.validity = CURRENT
      return write(data)

    with patch.object(self.port, "write", side_effect=reveal):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("cell_hint", "OK", "time_only", "cell_not_empty_pair"))
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(x.SENT.exists())
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_cell_readback_mismatch_preserves_proof(self):
    self.reset_boot()
    self.cell_time()
    original = x._confirmed_record()
    self.port.verify = CURRENT.replace("10080", "9990")
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("cell_hint", "OK", "failed", "window_mismatch"))
    self.assertEqual(x._confirmed_record(), original)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def can_boot(self):
    setter = self.reset_boot()
    self.port.commands["AT+QLTS=0"] = ['+QLTS: ""', "OK"]
    self.can_offset = self.enterContext(patch("openpilot.system.qcomgpsd.pq_clock.hint_offset", return_value=NOW+47445-18.))
    return setter

  def test_can_learn_two_days_then_replay_across_local_midnight_after_rtc_reset(self):
    from openpilot.system.qcomgpsd import pq_clock as pq

    def snapshot(day, h, m, s):
      # Five mirrored seconds ending at boot=18; instrument is eight seconds slow.
      pairs = pq.Pairs()
      for i in range(-4, 1):
        bits = 99<<28 | 14<<35 | day<<39 | h<<44 | m<<49 | (s+i)<<55
        for bus in (0, 1):
          pair = pairs.add(bus, 18+i, bits.to_bytes(8, "little"))
      return pair

    for day, stamp in ((23, NOW-pq.DAY), (24, NOW)):
      _, offset = snapshot(day, 15, 4, 52)
      fixes = [(18+i, stamp+i) for i in range(5, 10)]
      model = pq.learn(offset, fixes, f"B{day:012x}")
      self.assertEqual(model.qualified(), day == 24)
    self.assertEqual(pq.load().adjust, 8000)
    setter = self.reset_boot()
    self.port.commands["AT+QLTS=0"] = ['+QLTS: ""', "OK"]
    tag = "B000000000019"
    t, offset = snapshot(25, 4, 15, 37)
    x.time_floor._write_record(pq.live_path(), f"{tag}:{t*1000}:{round(offset*1000)}".encode())
    with patch("openpilot.system.qcomgpsd.fix_history.boot_tag", return_value=tag):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("can_hint", "OK", "can_reloaded", "can_empty_24h"))
    self.assertIn('AT+QGPSXTRATIME=0,"2026/12/20,20:15:45",1,0,5000', self.port.writes)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    setter.assert_called_once()
    self.assertTrue(x.time_floor.pending())
    self.assertEqual(x.time_floor.load(), NOW)
    self.assertEqual(pq.load(), model)
    self.assertIsNone(x.startup_clock())

  def test_can_rollback_uses_proof_once_before_native_start_without_setting_time(self):
    setter = self.can_boot()
    f = x.time_floor
    paths = (f.SAVED, f.SAVED.with_suffix(".rtc"), f.PROVISIONAL, f.RTC, x.CACHE.with_suffix(".confirmed"))
    before = [p.read_bytes() for p in paths]
    with patch.object(x, "best_cache") as raw, patch.object(x, "read_cache") as download, \
         patch.object(x.subprocess, "run") as net, patch.object(x.time, "sleep") as sleep:
      self.receiver().setup_quectel(Mock())
      self.assertEqual(x.take_startup_summary()[:4], ("can_hint", "OK", "can_reloaded", "can_empty_24h"))
      self.assertEqual(self.start_assistance(), "skipped")
    for action in (raw, download, net, sleep):
      action.assert_not_called()
    setter.assert_called_once()  # Date floor, never CAN.
    self.assertEqual([p.read_bytes() for p in paths], before)
    self.assertIsNone(x.startup_clock())
    self.assertFalse(self.worker.clock_ok())
    self.assertTrue(f.PROVISIONAL.with_suffix(".hint-used").exists())
    cmds = self.port.writes
    times = [s for s in cmds if s.startswith("AT+QGPSXTRATIME=")]
    self.assertEqual(times, ['AT+QGPSXTRATIME=0,"2026/12/20,20:15:45",1,0,5000'])
    self.assertEqual(cmds[:cmds.index(times[0])].count("AT+QGPSXTRADATA?"), 2)
    self.assertEqual(cmds[cmds.index(times[0])+1:cmds.index("data")].count("AT+QGPSXTRADATA?"), 2)
    load = f'AT+QGPSXTRADATA="{x.RAM}"'
    self.assertEqual([c for c in cmds if c in ("AT+QLTS=0", "AT+QLTS=1", "data", load, "AT+QGPSEND", "AT+QGPS=1")],
                     ["AT+QLTS=0", "data", load, "AT+QGPS=1"])

  def test_can_no_hint_without_empty_pair_reset_active_guard_and_confirmed_proof(self):
    self.can_boot()
    x.save_cache(x.CACHE, NOW+47444, BODY)
    rx = self.receiver()
    for case in ("current", "placeholder", "active", "not_reset", "no_proof"):
      with self.subTest(case=case):
        self.port = Port()
        self.port.commands["AT+QLTS=0"] = ['+QLTS: ""', "OK"]
        x.time_floor.RTC.write_text("478878" if case == "not_reset" else "23")
        if case in ("current", "placeholder"):
          self.port.validity = CURRENT if case == "current" else EPOCH
        elif case == "active":
          self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
        elif case == "no_proof":
          x.CACHE.with_suffix(".confirmed").unlink()
        rx.setup_quectel(Mock())
        self.assertFalse(any(c.startswith(("AT+QGPSXTRATIME=", "AT+QFUPL=", "AT+QGPSXTRADATA=")) for c in self.port.writes))
        self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_can_never_overrides_conflicting_or_timed_out_carrier(self):
    self.can_boot()
    rx = self.receiver()
    self.cell_time(zone="-32")
    rx.setup_quectel(Mock())
    self.assertIn("AT+QLTS=1", self.port.writes)
    self.assertFalse(any(c.startswith(("AT+QGPSXTRATIME=", "AT+QFUPL=")) for c in self.port.writes))
    self.port = Port()
    read = self.port.readline

    def timeout():
      if self.port.writes[-1] == "AT+QLTS=0":
        raise TimeoutError
      return read()

    with patch.object(self.port, "readline", side_effect=timeout):
      rx.setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[-1]["timeout_at"], "qlts_0")
    self.assertEqual(self.port.writes[-3:], ["AT+QLTS=0", 'AT+QGPSCFG="outport","usbnmea"', "AT+QGPS=1"])

  def test_can_lost_cache_while_acquiring_lock_never_sends_time_or_file(self):
    self.can_boot()
    rx = self.receiver()
    with patch.object(x, "read_confirmed", side_effect=[x._confirmed_record(), None]) as proof:
      rx.setup_quectel(Mock())
    self.assertEqual(proof.call_count, 2)
    self.assertEqual(x.take_startup_summary()[:4], ("can_hint", "not_sent", "skipped", "can_guard_changed"))
    self.assertFalse(any(c.startswith(("AT+QGPSXTRATIME=", "AT+QFUPL=")) for c in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_can_does_not_reopen_busy_modem_after_preliminary_probe(self):
    self.can_boot()

    def busy(ready, action, **kwargs):
      if "AT+QGPSXTRADATA?" in self.port.writes:
        raise BlockingIOError
      return action(self.port)

    with patch.object(x, "_with_modem", side_effect=busy) as modem:
      self.receiver().setup_quectel(Mock())
    self.assertEqual(modem.call_count, 2)
    self.assertEqual(x.take_startup_summary()[:3], ("none", "busy", "skipped"))
    self.assertEqual(self.port.writes[-2:], ['AT+QGPSCFG="outport","usbnmea"', "AT+QGPS=1"])

  def test_can_rechecks_guard_and_window_after_time_ack(self):
    self.can_boot()
    rx = self.receiver()
    for case in ("window", "lost", "changed", "deadline", "ntp"):
      with self.subTest(case=case):
        self.mono.return_value = 18.
        self.can_offset.return_value = NOW+47445-18.
        x.time_floor.PROVISIONAL.with_suffix(".hint-used").unlink(missing_ok=True)
        self.port = Port()
        self.port.commands["AT+QLTS=0"] = ['+QLTS: ""', "OK"]
        write = self.port.write

        def change(data, case=case, write=write):
          if data.startswith(b"AT+QGPSXTRATIME="):
            if case == "window":
              self.port.validity = CURRENT
            elif case == "lost":
              self.can_offset.return_value = None
            elif case == "changed":
              self.can_offset.return_value += 60
            elif case == "deadline":
              self.mono.return_value += x.START_BUDGET
            else:
              x.NTP_SYNC.touch()
          return write(data)

        with patch.object(self.port, "write", side_effect=change):
          rx.setup_quectel(Mock())
        self.assertEqual(sum(c.startswith("AT+QGPSXTRATIME=") for c in self.port.writes), 1)
        self.assertNotIn("data", self.port.writes)
        self.assertFalse(x.SENT.exists())
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_2a57_no_carrier_late_verified_clock_fast_repair(self):
    setter = self.reset_boot()
    self.port.commands["AT+QLTS=0"] = ['+QLTS: ""', "OK"]
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary(), ("none", "no_time", "skipped", "reset_no_cell_time"))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertNotIn("data", self.port.writes)
    self.mono.return_value = 743.7
    self.wall.return_value = NOW + 48171
    self.worker.confirm_time(self.wall())
    for delta, streak in ((0, 0), (70, 1), (140, 2)):
      self.mono.return_value = 743.7 + delta
      self.wall.return_value = NOW + 48171 + delta
      x.time_floor.RTC.write_text(str(749 + delta))
      self.worker.sync(lambda: False, setter, self.log)
      self.assertEqual(x.time_floor._anchor(x.time_floor.load())[1:], (bool(streak), streak))
    self.assertIn("error_s=-526277 elapsed_s=-478106", str(self.log.info.call_args_list))
    self.assertEqual(self.worker.next_save, self.mono()+900)
    setter.assert_called_once()
    self.assertNotIn("data", self.port.writes)

  def test_late_hotspot_with_provisional_wall_refreshes_download_only(self):
    setter = self.reset_boot()
    self.mono.return_value = 733.7
    utc = NOW + 19*x.HOUR
    raw = reply(utc, utc-300)[:-1] + b"Z"
    proof = x._confirmed_record()
    x.PENDING.touch()
    with patch.object(x.subprocess, "run", return_value=clock_reply(raw)) as curl:
      self.worker.maintain(lambda: True, lambda: True, setter, self.log)
      self.assertEqual(curl.call_count, 3)  # Two HTTPS time checks, one download.
      self.worker.maintain(lambda: True, lambda: True, setter, self.log)
      self.assertEqual(curl.call_count, 3)
    self.assertEqual(x.read_cache(x.CACHE, utc), (utc-300, BODY[:-1]+b"Z"))
    self.assertEqual(x._confirmed_record(), proof)
    self.assertTrue(x.PENDING.exists())
    self.assertFalse(self.port.writes)
    self.assertTrue(self.worker.provisional())
    self.assertFalse(self.worker.clock_ok())
    self.assertEqual(x.time_floor.load(), NOW)
    setter.assert_called_once()

  def test_late_hotspot_reference_loss_or_disagreement_cannot_replace_cache(self):
    setter = self.reset_boot()
    self.mono.return_value = 733.7
    utc = NOW + 19*x.HOUR
    x.save_cache(x.CACHE, NOW-300, BODY)
    proof = x._confirmed_record()
    for failure in ("expired", "disagree", "offline"):
      self.worker.next_fetch = self.worker.next_sync = 0.
      online = Mock(return_value=True)

      def fetch(*args, fail=failure, route=online, **kwargs):
        if fail == "expired":
          x.CLOCK_REF.unlink()
        elif fail == "disagree":
          x.remember_clock(utc+60)
        else:
          route.return_value = False
        return clock_reply(reply(utc, utc-10)[:-1]+b"Z")

      with patch.object(x, "network_utc", return_value=utc), patch.object(x.subprocess, "run", side_effect=fetch) as curl:
        self.worker.maintain(lambda: True, online, setter, self.log)
        curl.assert_called_once()
      self.assertEqual(x.read_cache(x.CACHE, utc), (NOW-300, BODY))
      self.assertEqual(x._confirmed_record(), proof)
      self.assertFalse(self.port.writes)
      self.assertFalse(self.worker.clock_ok())

  def test_early_parking_and_counter_past_old_anchor_do_not_cancel_repair(self):
    setter = self.reset_boot(anchor=300)
    x.NTP_SYNC.touch()
    for delta, streak in ((0, 0), (20, 0), (90, 1), (160, 2)):
      x.OFFROAD.write_bytes(b"1" if delta else b"0")
      self.mono.return_value = 743 + delta
      self.wall.return_value = NOW + 48171 + delta
      x.time_floor.RTC.write_text(str(749 + delta))
      self.worker.sync(lambda: False, setter, self.log)
      self.assertEqual(x.time_floor._anchor(x.time_floor.load())[2], streak)
    self.assertEqual(self.worker.next_save, self.mono()+900)

  def test_rtc_hint_never_opens_files_or_replays_1980_before_native_start(self):
    self.seed_confirmed()
    self.qualified_boot(gap=2874)
    self.port.validity = EPOCH
    original = x._confirmed_record()
    with patch.object(x.time, "sleep") as sleep, patch.object(x, "read_confirmed") as proof, patch.object(x, "best_cache") as cache:
      self.receiver().setup_quectel(Mock())
    sleep.assert_not_called()
    proof.assert_not_called()
    cache.assert_not_called()
    cmds = self.port.writes
    self.assertEqual(cmds.count("AT+QGPS=1"), 1)
    self.assertNotIn("data", cmds)
    self.assertFalse(any(cmd.startswith(("AT+QFUPL=", "AT+QFDEL=", "AT+QGPSXTRADATA=")) for cmd in cmds))
    self.assertEqual(cmds.count("AT+QGPSXTRADATA?"), 1)  # Untrusted status probe only.
    self.assertEqual(x.take_startup_summary(), ("rtc_hint", "OK", "time_only", "rtc_defer_offroad"))
    self.assertIsNone(x.take_startup_summary())
    self.assertIsNone(x.pending_receipt())
    self.assertFalse(x.SENT.exists())
    self.assertEqual(x._confirmed_record(), original)
    self.assertFalse(self.worker.clock_ok())

  def test_rtc_even_confirmed_file_is_rejected_by_transfer_guard(self):
    self.seed_confirmed()
    proof = x.read_confirmed(NOW)
    self.port.validity = EPOCH
    self.assertEqual(x.prepare(self.port, proof, lambda: True, starting=True, rtc_hint=True), "skipped")
    self.assertFalse(self.port.writes)

  def test_morning_wifi_verified_parked_then_evening_offline_reboot(self):
    self.port.verify = CURRENT
    self.worker.confirm_time(NOW)
    x.OFFROAD.write_bytes(b"1")
    with patch.object(x.subprocess, "run", return_value=clock_reply()) as fetch:
      self.worker.tick(x.parked_for_clock, lambda: True, self.log)
      fetch.assert_called_once()
      self.assertIn("wlan0", fetch.call_args.args[0])
    self.assertIsNotNone(x.pending_receipt())
    self.assertIsNone(x._confirmed_record())
    self.parked_tick(2)
    proof = x.read_confirmed(self.wall())
    self.assertEqual(proof.data, BODY)
    self.assertIsNone(x.pending_receipt())
    x.SENT.unlink()
    x.CACHE.unlink()  # Offline path must use the proof, not a download.
    self.port = Port()
    self.port.verify = ROLLED
    self.worker = x.Assistance()
    with patch.object(x.subprocess, "run", side_effect=AssertionError("unexpected network")):
      self.qualified_boot(gap=10*x.HOUR)
      self.receiver().setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertEqual(x.take_startup_summary()[:4], ("rtc_hint", "OK", "rtc_reloaded", "rtc_empty_12h"))
    self.assertEqual(x._confirmed_record(), proof)
    self.assertIsNone(x.startup_clock())

  def test_route36_offline_double_empty_replay_and_exact_readback(self):
    self.seed_confirmed()
    self.qualified_boot(gap=76, error=0)
    file = x.CACHE.with_suffix(".confirmed")
    original = file.read_bytes()
    self.port.verify = ROLLED
    with patch.object(x, "download") as net, patch.object(x, "best_cache") as raw, patch.object(x.time, "sleep") as sleep:
      self.receiver().setup_quectel(Mock())
    net.assert_not_called()
    raw.assert_not_called()
    sleep.assert_not_called()
    summary = x.take_startup_summary()
    self.assertEqual(summary[:4], ("rtc_hint", "OK", "rtc_reloaded", "rtc_empty_12h"))
    cmds = self.port.writes
    times = [s for s in cmds if s.startswith("AT+QGPSXTRATIME=")]
    self.assertEqual(len(times), 1)
    self.assertTrue(times[0].endswith(",1,0,5000"))
    self.assertEqual(cmds[cmds.index(times[0])+1:cmds.index("data")].count("AT+QGPSXTRADATA?"), 2)
    self.assertEqual(cmds.count("data"), 1)
    load = f'AT+QGPSXTRADATA="{x.RAM}"'
    self.assertEqual(cmds.count(load), 1)
    self.assertLess(cmds.index("data"), cmds.index(load))
    self.assertLess(cmds.index(load), cmds.index("AT+QGPS=1"))
    self.assertEqual(cmds.count("AT+QGPS=1"), 1)
    self.assertTrue(self.worker.provisional())
    self.assertIsNone(x.startup_clock())
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(file.read_bytes(), original)
    self.port.validity = '+QGPSXTRADATA: 0,"1980/01/05,19:00:00"'
    x.assist_start(self.log, lambda: False)
    self.assertEqual(cmds.count("data"), 1)
    self.assertEqual(sum(s.startswith("AT+QGPSXTRATIME=") for s in cmds), 1)

  def test_rtc_replay_overnight_requires_two_tight_checks(self):
    self.seed_confirmed()
    self.qualified_boot(gap=47732, spans=2)
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("rtc_hint", "OK", "rtc_reloaded", "rtc_empty_24h"))
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_rtc_replay_overnight_single_check_time_only(self):
    self.seed_confirmed()
    self.qualified_boot(gap=47732)
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:3], ("rtc_hint", "OK", "time_only"))
    self.assertNotIn("data", self.port.writes)

  def test_rtc_rechecks_window_after_time_and_does_not_overwrite(self):
    self.seed_confirmed()
    self.qualified_boot()
    empty = self.port.validity
    for before, after in (([empty, empty], [CURRENT]), ([empty, empty], [empty, EPOCH]), ([empty, empty], ["ERROR"]),
                          ([empty, empty], [empty, '+QGPSXTRADATA: 0,"invalid"']), ([empty, EPOCH], []), (["ERROR", empty], []),
                          ([empty, empty], [empty, '+QGPSXTRADATA: 0,"2026/13/30,25:00:00"'])):
      self.port = Port()
      write = self.port.write
      replies = iter(before+after)
      def reply(data, replies=replies, write=write):
        if data == b"AT+QGPSXTRADATA?\r":
          self.port.validity = next(replies)
        return write(data)
      x.time_floor.PROVISIONAL.with_suffix(".hint-used").unlink(missing_ok=True)
      with self.subTest(before=before, after=after), patch.object(self.port, "write", side_effect=reply):
        self.receiver().setup_quectel(Mock())
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
        self.assertNotIn("data", self.port.writes)
        self.assertFalse(x.SENT.exists())

  def test_rtc_replay_mismatch_never_creates_proof(self):
    self.seed_confirmed()
    original = x._confirmed_record()
    self.qualified_boot()
    self.port.verify = CURRENT.replace("10080", "9990")
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("rtc_hint", "OK", "failed", "window_mismatch"))
    self.assertEqual(x._confirmed_record(), original)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertIsNone(x.pending_receipt())
    self.assertIsNone(x.startup_clock())

  def test_rtc_replay_ack_without_exact_readback_stays_pending(self):
    self.seed_confirmed()
    original = x._confirmed_record()
    self.qualified_boot()
    self.port.verify = EPOCH
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("rtc_hint", "OK", "pending", "readback_unconfirmed"))
    self.assertEqual(x.pending_receipt().replay, 1)
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertEqual(x._confirmed_record(), original)
    self.assertIsNone(x.startup_clock())

  def test_rtc_1980_waits_for_verified_parked_maintenance(self):
    self.seed_confirmed()
    self.qualified_boot(gap=2874)
    self.port.validity = EPOCH
    x.assist_start(self.log, lambda: False)
    self.parked_tick(1)
    self.assertNotIn("data", self.port.writes)
    x.OFFROAD.write_bytes(b"0")
    x.NTP_SYNC.touch()
    self.worker.sync(lambda: False, Mock(), self.log)
    self.parked_tick(1)
    self.assertNotIn("data", self.port.writes)
    x.OFFROAD.write_bytes(b"1")
    self.parked_tick(1)
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertIsNotNone(x.pending_receipt())
    self.parked_tick(2)
    self.assertIsNone(x.pending_receipt())
    self.assertIn("deferred confirmed", str(self.log.info.call_args_list))

  def test_rtc_cache_tamper_expiry_margin_and_duplicate_ack_do_not_upload(self):
    self.seed_confirmed()
    self.qualified_boot()
    file = x.CACHE.with_suffix(".confirmed")
    original = file.read_bytes()
    x.save_cache(x.CACHE, NOW, BODY)
    now = int(self.wall())
    for case in ("corrupt", "expired", "near_start", "near_end", "sent"):
      file.write_bytes(original)
      if case == "corrupt":
        file.write_bytes(original[:-1]+b"!")
      elif case == "sent":
        x.SENT.touch()
      else:
        start, end = {"expired": (now-3601, now-1), "near_start": (now-299, now+3600), "near_end": (now-3600, now+299)}[case]
        x._write_cache(file, f"v1:{now-800}:{start}:{end}".encode(), BODY)
      x.time_floor.PROVISIONAL.with_suffix(".hint-used").unlink(missing_ok=True)
      self.port = Port()
      with self.subTest(case=case):
        self.receiver().setup_quectel(Mock())
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
        self.assertNotIn("data", self.port.writes)
        self.assertEqual(x.take_startup_summary()[:3], ("rtc_hint", "OK", "time_only"))

  def test_rtc_guard_rechecked_during_transfer(self):
    self.seed_confirmed()
    self.qualified_boot()
    tick, boot = x.time_floor.RTC.read_bytes(), self.mono()
    for case in ("verified", "expired", "reset", "disabled"):
      self.port = Port()
      x.DISABLE.unlink(missing_ok=True)
      x.NTP_SYNC.unlink(missing_ok=True)
      x.time_floor.PROVISIONAL.with_suffix(".hint-used").unlink(missing_ok=True)
      x.time_floor.RTC.write_bytes(tick)
      self.mono.return_value = boot
      write = self.port.write
      def change(data, write=write, case=case):
        if data == BODY:
          if case == "verified":
            x.NTP_SYNC.touch()
          elif case == "expired":
            self.mono.return_value += 1.6
          elif case == "reset":
            x.time_floor.RTC.write_text("5")
          else:
            x.DISABLE.touch()
        return write(data)
      with self.subTest(case=case), patch.object(self.port, "write", side_effect=change):
        self.receiver().setup_quectel(Mock())
        self.assertEqual(self.port.writes.count("data"), 1)
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
        self.assertEqual(sum(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes), 1)
        self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
        self.assertFalse(x.SENT.exists())

  def test_rtc_timeout_after_hint_keeps_native_start_and_has_no_followup(self):
    self.seed_confirmed()
    self.qualified_boot()
    read = self.port.readline
    def timeout():
      if self.port.writes.count("AT+QGPSXTRADATA?") == 3:
        raise TimeoutError
      return read()
    with patch.object(self.port, "readline", side_effect=timeout):
      self.receiver().setup_quectel(Mock())
    summary = x.take_startup_summary()
    self.assertEqual(summary[:4], ("rtc_hint", "OK", "failed", "TimeoutError"))
    self.assertEqual(summary[-1]["timeout_at"], "rtc_window")
    self.assertEqual(self.port.writes[-3:], ["AT+QGPSXTRADATA?", 'AT+QGPSCFG="outport","usbnmea"', "AT+QGPS=1"])
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(x.SENT.exists())

  def test_parked_ram_cleanup_requires_explicit_preconnect_collision(self):
    for cmd, answer, stopped in (("AT+QFUPL=", "407", True), ("AT+QFUPL=", "407", False), ("AT+QFUPL=", "405", True),
                                 ("data", "407", True)):
      self.port = Port()
      write = self.port.write
      def collide(data, write=write, cmd=cmd, answer=answer, stopped=stopped):
        n = write(data)
        if self.port.writes[-1].startswith(cmd):
          self.port.lines = [f"+CME ERROR: {answer}"]
          if not stopped:
            self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
        return n
      clean = cmd != "data" and answer == "407" and stopped
      with self.subTest(cmd=cmd, answer=answer, stopped=stopped), patch.object(self.port, "write", side_effect=collide):
        if clean:
          self.assertEqual(x.prepare(self.port, (NOW-5, BODY), lambda: True, phase="offroad"), "ram cleared")
        else:
          with self.assertRaises(x.ModemRejected):
            x.prepare(self.port, (NOW-5, BODY), lambda: True, phase="offroad")
        self.assertEqual(self.port.writes.count(f'AT+QFDEL="{x.RAM}"'), int(clean))
        self.assertEqual(sum(s.startswith("AT+QFUPL=") for s in self.port.writes), 1)
        self.assertFalse(x.SENT.exists())

  def test_no_utc_probe_cannot_supply_one_of_the_pair(self):
    self.seed_confirmed()
    self.qualified_boot(gap=2874)
    replies = iter([EPOCH, "ERROR", EPOCH])
    write = self.port.write
    probe = x.probe_window
    def verified_after_probe(log):
      result = probe(log)
      x.NTP_SYNC.touch()
      return result

    def transient(data):
      if data == b"AT+QGPSXTRADATA?\r":
        self.port.validity = next(replies)
      return write(data)
    with patch.object(self.port, "write", side_effect=transient), patch.object(x, "probe_window", side_effect=verified_after_probe):
      self.receiver().setup_quectel(Mock())
    self.assertNotIn("data", self.port.writes)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertEqual(x.take_startup_summary(), ("verified", "OK", "skipped", "epoch_not_paired"))

  def test_verified_epoch_readback_not_success_or_another_transfer(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    self.port.validity = self.port.verify = EPOCH
    original = x._confirmed_record()
    self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary(), ("verified", "OK", "pending", "readback_unconfirmed"))
    self.assertIsNotNone(x.pending_receipt())
    self.assertEqual(x._confirmed_record(), original)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    x.assist_start(self.log, lambda: False)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_epoch_do_not_overwrite_current_after_utc_verification(self):
    self.seed_confirmed()
    self.port.validity = EPOCH
    x.NTP_SYNC.touch()
    x.assist_start(self.log, lambda: False)
    self.assertEqual(x.take_startup_summary(), ("verified", "OK", "reloaded", "paired_1980", "3.1"))
    x.assist_start(self.log, lambda: False)
    self.assertEqual(x.take_startup_summary(), ("verified", "OK", "current", "receiver_valid", "3.1"))
    self.port.validity = EPOCH
    x.assist_start(self.log, lambda: False)
    self.assertEqual(x.take_startup_summary(), ("verified", "OK", "skipped", "already_sent"))
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_diagnostic_handoff_expires_and_never_crosses_processes(self):
    for other_process in (True, False):
      x.assist_start(self.log, lambda: False)
      if other_process:
        with patch.object(x.os, "getpid", return_value=-1):
          self.assertIsNone(x.take_startup_summary())
      else:
        self.mono.return_value += 31
        self.assertIsNone(x.take_startup_summary())

  def test_offline_60h_boot_only_hints_once_without_promoting_utc(self):
    self.seed_confirmed()
    file = x.CACHE.with_suffix(".confirmed")
    original = file.read_bytes()
    setter = self.qualified_boot(gap=60 * 3600, spans=3)
    with patch.object(x, "download") as net, patch.object(x, "network_utc") as sync:
      self.receiver().setup_quectel(Mock())
    net.assert_not_called()
    sync.assert_not_called()
    cmds = self.port.writes
    hints = [cmd for cmd in cmds if "XTRATIME=" in cmd]
    self.assertEqual(len(hints), 1)
    self.assertTrue(hints[0].endswith(",1,0,5000"))
    self.assertLess(cmds.index(hints[0]), cmds.index("AT+QGPS=1"))
    self.assertEqual(cmds.count("AT+QGPS=1"), 1)
    self.assertEqual(x.take_startup_summary(), ("rtc_hint", "OK", "time_only", "rtc_defer_offroad"))
    self.assertEqual(setter.call_count, 1)
    self.assertTrue(self.worker.provisional())
    self.assertFalse(self.worker.clock_ok())
    self.assertIsNone(x.startup_clock())
    self.assertEqual(file.read_bytes(), original)
    x.assist_start(self.log, lambda: False)
    self.assertNotIn("data", cmds)
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', cmds)
    self.assertEqual(cmds.count(hints[0]), 1)

  def test_checked_rtc_only_gives_a_nonforcing_prestart_hint(self):
    setter = self.qualified_boot()
    x.save_cache(x.CACHE, NOW-300, BODY)
    rx = self.receiver()
    with patch.object(x, "load_modem") as load, patch.object(x, "download") as download:
      rx.setup_quectel(Mock())
    load.assert_not_called()
    download.assert_not_called()
    self.assertEqual(setter.call_count, 1)  # Only the original parked restore.
    self.assertTrue(self.worker.provisional())
    self.assertFalse(self.worker.clock_ok())
    self.assertIsNone(x.startup_clock())
    self.assertFalse(x.CLOCK_REF.exists())
    utc = dt.datetime.fromtimestamp(NOW + 132, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    cmd = f'AT+QGPSXTRATIME=0,"{utc}",1,0,5000'
    self.assertEqual([s for s in self.port.writes if s.startswith("AT+QGPSXTRATIME=")], [cmd])
    self.assertLess(self.port.writes.index(cmd), self.port.writes.index("AT+QGPS=1"))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertNotIn("data", self.port.writes)
    self.assertIn("prestart rtc_hint time_inject=OK attempts=1", str(self.log.info.call_args_list))

  def test_over_72h_never_uses_provisional_time_even_with_confirmed_data(self):
    self.seed_confirmed()
    self.qualified_boot(gap=73 * 3600, spans=3)
    self.receiver().setup_quectel(Mock())
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(any("XTRATIME=" in cmd for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_verified_utc_preempts_older_than_72h_rtc_and_uses_valid_cache(self):
    self.seed_confirmed()
    self.qualified_boot(gap=80 * 3600, spans=3)
    x.NTP_SYNC.touch()
    with patch.object(x, "load_modem", side_effect=lambda *a, **kw: x.prepare(self.port, *a, **kw)):
      self.receiver().setup_quectel(Mock())
    self.assertIn("prestart loaded", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())

  def test_verified_replay_requires_exact_window_and_preserves_original(self):
    self.seed_confirmed()
    self.port.verify = CURRENT.replace("10080", "9990")
    self.qualified_boot(gap=26 * 3600, spans=2)
    x.NTP_SYNC.touch()
    self.receiver().setup_quectel(Mock())
    self.assertIn("readback differs", str(self.log.warning.call_args_list))
    self.assertNotIn("prestart loaded", str(self.log.info.call_args_list))
    self.assertEqual(x.read_confirmed(NOW).window, x.decode_window([CURRENT], NOW))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_nonempty_modem_keeps_data_even_when_shorter_than_cache(self):
    self.seed_confirmed()
    self.qualified_boot()
    self.port.validity = GOOD.replace("1440", "60")
    self.receiver().setup_quectel(Mock())
    self.assertNotIn("data", self.port.writes)
    self.assertIn("prestart rtc_hint time only", str(self.log.info.call_args_list))

  def test_rejected_rtc_hint_cannot_trigger_file_injection(self):
    self.seed_confirmed()
    self.qualified_boot()
    utc = dt.datetime.fromtimestamp(NOW + 132, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    cmd = f'AT+QGPSXTRATIME=0,"{utc}",1,0,5000'
    self.port.commands[cmd] = ["ERROR"]
    self.receiver().setup_quectel(Mock())
    self.assertEqual(self.port.writes.count(cmd), 1)
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
    self.assertNotIn(f'AT+QFDEL="{x.RAM}"', self.port.writes)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_start_waits_for_ack_not_a_fixed_sleep_or_deferred_proof(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    load = f'AT+QGPSXTRADATA="{x.RAM}"'
    for latency, state in ((0., "loaded"), (.8, "loaded"), (1.5, "failed")):
      with self.subTest(latency=latency), patch.object(x.time, "sleep") as wait:
        x.SENT.unlink(missing_ok=True)
        x.CACHE.with_suffix(".confirmed").unlink(missing_ok=True)
        self.mono.return_value = 20.
        self.port = Port()
        read = self.port.readline
        def slow_reply(read=read, latency=latency):
          if self.port.writes[-1] == load and self.mono.return_value < 20 + latency:
            self.mono.return_value += .05
            if self.mono.return_value < 20 + latency:
              return b""
          return read()

        with patch.object(self.port, "readline", side_effect=slow_reply):
          rx.setup_quectel(Mock())
        self.assertEqual(x.take_startup_summary()[:3], ("verified", "OK", state))
        self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
        self.assertEqual(self.port.writes.count(load), 1)
        wait.assert_not_called()
        self.assertAlmostEqual(self.mono.return_value-20, min(1., latency), places=3)
        if state == "failed":
          self.assertEqual(self.port.writes[-3:], [load, 'AT+QGPSCFG="outport","usbnmea"', "AT+QGPS=1"])
          self.assertIsNone(x._confirmed_record())
        else:
          self.assertIn(f"load_ack_ms={round(latency*1000)} readback_ms=0", str(self.log.info.call_args_list))

  def test_no_room_for_load_retains_time_only_and_checks_before_and_after_ram(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    for delay_at in (b"AT+QGPSXTRA?\r", BODY):
      self.port = Port()
      write = self.port.write
      def delayed(data, at=delay_at, write=write):
        if data == at:
          self.mono.return_value += .95
        return write(data)

      with patch.object(self.port, "write", side_effect=delayed):
        rx.setup_quectel(Mock())
      self.assertEqual(x.take_startup_summary()[:4], ("verified", "OK", "time_only", "load_budget"))
      self.assertEqual(self.port.writes.count("data"), int(delay_at == BODY))
      self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
      self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_c390_ram_ack_timeout_keeps_verified_time_and_single_native_start(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    read = self.port.readline
    def delayed():
      if self.port.writes[-1] == "data":
        self.mono.return_value += 1.067
        return b""
      return read()
    with patch.object(self.port, "readline", side_effect=delayed), patch.object(x.time, "sleep") as wait:
      self.receiver().setup_quectel(Mock())
    wait.assert_called_once_with(2.2)
    summary = x.take_startup_summary()
    self.assertEqual(summary[:4], ("verified", "OK", "failed", "TimeoutError"))
    self.assertEqual((summary[-1]["timeout_at"], summary[-1]["timeout_ms"]), ("upload_ack", "1067"))
    ops = [s.split("=")[0] for s in self.port.writes]
    self.assertEqual(ops.count("AT+QGPSXTRATIME"), 1)
    self.assertLess(ops.index("AT+QGPSXTRATIME"), ops.index("AT+QFUPL"))
    self.assertEqual(ops[ops.index("data"):], ["data", "AT+QGPSCFG", "AT+QGPS"])
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertIsNone(x.pending_receipt())
    self.assertFalse(x.SENT.exists())

  def test_verified_time_reveals_window_before_ram_transfer(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    write = self.port.write
    def reveal(data):
      if data.startswith(b"AT+QGPSXTRATIME="):
        self.port.validity = CURRENT
      return write(data)
    with patch.object(self.port, "write", side_effect=reveal):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("verified", "OK", "current", "valid_after_time"))
    self.assertNotIn("data", self.port.writes)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_parked_ack_can_arrive_after_one_second(self):
    for phase in ("offroad", "recovery"):
      self.port = Port()
      read = self.port.readline
      start = self.mono.return_value
      def delayed(read=read, start=start):
        if self.port.writes[-1] == "data" and self.mono.return_value - start < 1.1:
          self.mono.return_value += .1
          return b""
        return read()
      with self.subTest(phase=phase), patch.object(x, "SENT", x.SENT.parent / phase), patch.object(self.port, "readline", side_effect=delayed):
        txn = x.TimeInjection(self.log, phase)
        result = x.prepare(self.port, (NOW-300, BODY), lambda: True, phase=phase, injection=txn, recover=phase == "recovery")
        self.assertEqual(result, "pending")
        self.assertGreater(txn.upload_ms, 1000)
        self.assertLessEqual(x.pending_receipt().time_ms, int(start * 1000))
        self.assertEqual(self.port.writes.count("data"), 1)

  def test_verified_upload_deadline_does_not_block_native_start(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    upload = x.upload

    def slow(port, data, **kwargs):
      upload(port, data, **kwargs)
      self.mono.return_value += 1.6

    with patch.object(x, "upload", side_effect=slow):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
    self.assertNotIn("prestart loaded", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_readback_cannot_spend_another_query_interval_when_budget_is_low(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    load = f'AT+QGPSXTRADATA="{x.RAM}"'
    write = self.port.write
    def delayed(data):
      if data == BODY:
        self.mono.return_value += .6
      if data.strip() == load.encode():
        self.mono.return_value += .75
      return write(data)

    with patch.object(self.port, "write", side_effect=delayed):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(x.take_startup_summary()[:4], ("verified", "OK", "pending", "readback_deferred"))
    self.assertIsNotNone(x.pending_receipt())
    self.assertNotIn("AT+QGPSXTRADATA?", self.port.writes[self.port.writes.index(load):])
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_lost_verification_during_upload_cancels_commands_and_cleans_ram(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    write = self.port.write

    def lose_sync(data):
      if data == BODY:
        x.NTP_SYNC.unlink()
      return write(data)

    with patch.object(self.port, "write", side_effect=lose_sync):
      self.receiver().setup_quectel(Mock())
    self.assertEqual(self.port.writes.count("data"), 1)
    cleanup = f'AT+QFDEL="{x.RAM}"'
    self.assertEqual(self.port.writes.count(cleanup), 1)
    self.assertLess(self.port.writes.index("data"), self.port.writes.index(cleanup))
    self.assertLess(self.port.writes.index(cleanup), self.port.writes.index("AT+QGPS=1"))
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRADATA=") for cmd in self.port.writes))
    self.assertEqual(sum(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes), 1)
    self.assertFalse(any("XTRATIME=" in cmd for cmd in self.port.writes[self.port.writes.index("data"):]))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_hint_rejection_never_forces_or_retries(self):
    self.qualified_boot()
    utc = dt.datetime.fromtimestamp(NOW + 132, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    self.port.commands[f'AT+QGPSXTRATIME=0,"{utc}",1,0,5000'] = ["ERROR"]
    self.receiver().setup_quectel(Mock())
    x.assist_start(self.log, lambda: False)  # a restarted process in the same boot
    self.assertEqual(sum(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes), 1)
    self.assertIn("rtc_hint time_inject=rejected", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_hint_skipped_after_unknown_status_delivery(self):
    self.qualified_boot()
    with patch.object(x, "command", side_effect=TimeoutError) as call:
      self.receiver().setup_quectel(Mock())
    self.assertEqual(call.call_count, 1)
    self.assertEqual(call.call_args.args[1], "AT+QGPSXTRADATA?")
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())

  def test_hint_disabled_or_boot_too_late(self):
    self.qualified_boot()
    x.DISABLE.touch()
    x.assist_start(self.log, lambda: False)
    self.assertEqual(self.port.writes, [])
    x.DISABLE.unlink()
    self.assertFalse(x.time_floor.record_hint(NOW, NOW + 72 * 3600 + 1, 30))
    self.assertIsNone(x.time_floor.receiver_hint(181, NOW+263))

  def test_hint_replaced_if_ntp_arrives_during_modem_checks(self):
    self.qualified_boot()
    write = self.port.write
    def sync(data):
      if data == b"AT+QGPSXTRA?\r":
        x.NTP_SYNC.touch()
      return write(data)
    with patch.object(self.port, "write", side_effect=sync):
      x.assist_start(self.log, lambda: False)
    self.assertTrue(x.NTP_SYNC.exists())
    times = [s for s in self.port.writes if s.startswith("AT+QGPSXTRATIME=")]
    self.assertEqual(len(times), 1)
    self.assertTrue(times[0].endswith(",1,1,5000"))
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())
    self.assertIn("handoff=rtc_hint->verified", str(self.log.info.call_args_list))

  def test_ntp_during_rtc_hint_does_not_trigger_second_write(self):
    self.seed_confirmed()
    self.qualified_boot()
    self.port.validity = EPOCH
    write = self.port.write

    def sync_during_hint(data):
      if data.startswith(b"AT+QGPSXTRATIME="):
        x.NTP_SYNC.touch()
      return write(data)

    with patch.object(self.port, "write", side_effect=sync_during_hint):
      self.receiver().setup_quectel(Mock())
    self.assertTrue(x.NTP_SYNC.exists())
    self.assertEqual(x.take_startup_summary(), ("rtc_hint", "OK", "time_only", "rtc_defer_offroad"))
    self.assertEqual(sum(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes), 1)
    self.assertNotIn("data", self.port.writes)
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_bad_rtc_history_does_not_authorize_a_hint(self):
    self.qualified_boot(error=3)
    self.assertTrue(self.worker.provisional())
    self.assertFalse(x.Startup(self.log, lambda: False).select())
    self.assertEqual(self.port.writes, [])

  def check_handoff(self, sync):
    self.seed_confirmed()
    self.qualified_boot(gap=47732)
    write = self.port.write
    synced = False

    def complete(data):
      nonlocal synced
      if data.strip() == b"AT+QGPSXTRA?" and not synced:
        sync()
        synced = True
      return write(data)

    with patch.object(self.port, "write", side_effect=complete), patch.object(x, "download") as net:
      self.receiver().setup_quectel(Mock())
    net.assert_not_called()
    commands = self.port.writes
    self.assertTrue(synced)
    self.assertEqual(commands.count("data"), 1)
    self.assertEqual(commands.count(f'AT+QGPSXTRADATA="{x.RAM}"'), 1)
    times = [cmd for cmd in commands if cmd.startswith("AT+QGPSXTRATIME=")]
    self.assertEqual(len(times), 1)
    self.assertTrue(times[0].endswith(",1,1,5000"))
    self.assertEqual(commands.count("AT+QGPS=1"), 1)
    self.assertLess(commands.index(times[0]), commands.index("AT+QGPS=1"))
    self.assertFalse(x.time_floor.PROVISIONAL.with_suffix(".hint-used").exists())
    info = str(self.log.info.call_args_list)
    self.assertEqual(info.count("handoff=rtc_hint->verified"), 1)
    self.assertIn("prestart loaded", info)

  def test_ntp_after_rtc_checks_restarts_only_the_read_only_phase(self):
    self.check_handoff(x.NTP_SYNC.touch)

  def test_verified_reference_after_rtc_checks_preloads_once(self):
    self.check_handoff(lambda: x.remember_clock(self.wall()))

  def test_handoff_does_not_replenish_deadline(self):
    self.seed_confirmed()
    self.qualified_boot()
    write = self.port.write

    def late(data):
      if data.strip() == b"AT+QGPSXTRA?" and not x.NTP_SYNC.exists():
        self.mono.return_value += .6  # Near the end of the 0.65-second RTC time-only budget.
        x.NTP_SYNC.touch()
      elif x.NTP_SYNC.exists():
        self.mono.return_value += .2
      return write(data)

    with patch.object(self.port, "write", side_effect=late):
      self.receiver().setup_quectel(Mock())
    self.assertIn("handoff=rtc_hint->verified", str(self.log.info.call_args_list))
    self.assertFalse(any(s.startswith(("AT+QFUPL=", "AT+QGPSXTRATIME=", "AT+QGPSXTRADATA=")) for s in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_unsafe_modem_status_never_falls_through_to_standalone_time(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    for cached in (False, True):
      if cached:
        x.save_cache(x.CACHE, NOW-300, BODY)
      for cmd, answer in (("AT+CGMM", ["other"]), ("AT+QGPS?", ["+QGPS: 1"]),
                          ("AT+QGPS?", []), ("AT+QGPS?", ["+QGPS: 0", "+QGPS: 1"]),
                          ("AT+QGPSXTRA?", ["+QGPSXTRA: 0"]), ("AT+QGPSXTRA?", ["+QGPSXTRA: 1", "+QGPSXTRA: 0"])):
        with self.subTest(cache=cached, cmd=cmd, answer=answer):
          self.port = Port()
          self.port.commands[cmd] = [*answer, "OK"]
          rx.setup_quectel(Mock())
          self.assertFalse(any(s.startswith(("AT+QFUPL=", "AT+QGPSXTRATIME=", "AT+QGPSXTRADATA=", "AT+QFDEL="))
                               for s in self.port.writes))
          self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_hint_expiry_reset_and_wall_or_modem_disagreement(self):
    self.qualified_boot()
    f = x.time_floor
    for tick, wall, boot in [(2000104, NOW+132, 50), (2000132, NOW+140, 50), (2000136, NOW+132, 50),
                             (2000251, NOW+251, 169), (10, NOW+132, 50)]:
      f.RTC.write_text(str(tick))
      self.assertIsNone(f.receiver_hint(boot, wall))
    f.RTC.write_text("2000132")
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    x.assist_start(self.log, lambda: False)
    self.assertFalse(any(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes))
    f.PROVISIONAL.write_bytes(b"corrupt")
    self.assertFalse(x.Startup(self.log, lambda: False).select())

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
    x.OFFROAD.write_bytes(b"0")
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

  def test_manager_1_0_is_offroad_alone_allows_restore(self):
    setter = self.cold_boot()
    self.assertEqual(x.OFFROAD.read_bytes(), b"1")
    self.assertTrue(x.parked_for_clock())
    self.worker.sync(lambda: False, setter, self.log)
    setter.assert_called_once()
    self.assertTrue(self.worker.provisional())

  def test_parked_requires_exact_manager_boolean(self):
    self.assertFalse(x.parked_for_clock())
    for value in (b"", b"0", b"true", b" 1", b"1\n", b"1\x00", b"11"):
      with self.subTest(value=value):
        x.OFFROAD.write_bytes(value)
        self.assertFalse(x.parked_for_clock())

  def test_restore_needs_stable_offroad_flag_and_early_boot(self):
    setter = self.cold_boot()
    x.OFFROAD.unlink()
    x.Assistance().sync(lambda: False, setter, self.log)
    x.OFFROAD.write_bytes(b"0")
    x.Assistance().sync(lambda: False, setter, self.log)
    x.OFFROAD.write_bytes(b"1")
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

  def start_assistance(self):
    return x.before_start(x.Startup(self.log, lambda: False))

  def test_prestart_without_cache_is_read_only_until_verified(self):
    self.port.validity = GOOD
    self.assertEqual(self.start_assistance(), "skipped")
    self.assertIn("remaining_s=unknown", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes, ["AT+QGPSXTRADATA?"])
    x.NTP_SYNC.touch()
    self.assertEqual(self.start_assistance(), "time only")
    self.assertIn("remaining_s=86100", str(self.log.info.call_args_list))
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 2)
    self.assertNotIn("data", self.port.writes)

  def test_verified_during_probe_can_preload(self):
    x.save_cache(x.CACHE, NOW-300, BODY)
    def probe(ready, action, **kwargs):
      if kwargs.get("probe"):
        x.NTP_SYNC.touch()
      return action(self.port)
    with patch.object(x, "_with_modem", side_effect=probe):
      self.assertEqual(self.start_assistance(), "loaded")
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
      self.assertEqual(self.start_assistance(), "skipped")
      x.NTP_SYNC.touch()
      x.save_cache(x.CACHE, NOW-24*x.HOUR, BODY)
      self.assertEqual(self.start_assistance(), "time only")
      x.CACHE.write_bytes(b"bad cache")
      self.assertEqual(self.start_assistance(), "time only")
      self.assertNotIn("data", self.port.writes)
      download.assert_not_called()
      load.assert_not_called()

  def test_prestart_verified_utc_without_system_sync(self):
    x.remember_clock(NOW)
    self.wall.return_value = NOW-23484025
    self.valid.return_value = False
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "load_modem", side_effect=lambda *a, **kw: x.prepare(self.port, *a, **kw)):
      x.assist_start(self.log, lambda: False)
    self.log.info.assert_called_with("EG25 XTRA: prestart loaded")
    utc = dt.datetime.fromtimestamp(NOW, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    self.assertIn(f'AT+QGPSXTRATIME=0,"{utc}",1,1,5000', self.port.writes)
    self.assertFalse(any(s.startswith(("AT+QGPS=", "AT+QGPSEND")) for s in self.port.writes))

  def test_skip_late_or_disabled_prestart(self):
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    with patch.object(x, "load_modem", return_value="busy") as load:
      self.assertEqual(self.start_assistance(), "busy")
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

  def test_parked_worker_cancels_when_offroad_flag_clears(self):
    x.OFFROAD.write_bytes(b"1")
    x.save_cache(x.CACHE, NOW-300, BODY)
    self.worker.confirm_time(NOW)
    write = self.port.write

    def transitioning(data):
      if data.strip() == b"AT+QGPSXTRA?":
        x.OFFROAD.write_bytes(b"0")
      return write(data)

    with patch.object(self.port, "write", side_effect=transitioning):
      self.worker.tick(x.parked_for_clock, lambda: False, self.log)
    self.assertFalse(x.parked_for_clock())
    self.assertFalse(any("=" in cmd for cmd in self.port.writes))

  def test_startup_keeps_receiver_data_even_inside_refresh_window(self):
    x.NTP_SYNC.touch()
    x.save_cache(x.CACHE, NOW-300, BODY)
    self.port.validity = GOOD.replace("1440", "60")
    self.assertEqual(self.start_assistance(), "current")
    self.assertEqual(sum(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes), 1)
    self.assertNotIn("data", self.port.writes)

  def test_startup_prefers_proof_while_parked_refresh_can_use_newer_download(self):
    self.seed_confirmed()
    replacement = BODY[:-1] + b"Z"
    x.save_cache(x.CACHE, NOW-100, replacement)
    self.assertEqual(x.best_cache(NOW), (NOW-100, replacement))
    x.NTP_SYNC.touch()
    self.assertEqual(self.start_assistance(), "loaded")
    self.assertTrue(x.already_sent(x.hashlib.sha256(BODY).digest()))

  def test_engine_becomes_active_after_time_ack_prevents_file_injection(self):
    self.seed_confirmed()
    x.NTP_SYNC.touch()
    write = self.port.write

    def start_engine(data):
      if data.startswith(b"AT+QGPSXTRATIME="):
        self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
      return write(data)

    with patch.object(self.port, "write", side_effect=start_engine):
      self.receiver().setup_quectel(Mock())
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRADATA=") for cmd in self.port.writes))
    self.assertFalse(x.SENT.exists())
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_offline_cache_rechecks_once_after_native_shutdown(self):
    self.seed_confirmed()
    self.worker.confirm_time(NOW)
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    x.OFFROAD.write_bytes(b"1")
    with patch.object(x, "download") as net, patch.object(x.time, "sleep") as wait:
      self.parked_tick(0)
      self.assertEqual(self.worker.wake_at, self.mono.return_value + 2)
      self.port.commands["AT+QGPS?"] = ["+QGPS: 0", "OK"]
      self.parked_tick(1)
      self.assertFalse(any("=" in cmd for cmd in self.port.writes))
      self.parked_tick(1)
      self.assertEqual(self.port.writes.count("data"), 1)
      self.assertEqual(x.pending_receipt().replay, 1)
      self.parked_tick(1)
      self.assertIsNone(x.pending_receipt())
      self.assertFalse(any(cmd.startswith(("AT+QGPS=", "AT+QGPSEND")) for cmd in self.port.writes))
      net.assert_not_called()
      wait.assert_not_called()

  def test_shutdown_recheck_is_bounded_and_fails_closed(self):
    for case in ("running", "onroad", "clock", "expired", "recovery"):
      with self.subTest(case=case):
        self.port = Port()
        self.worker = x.Assistance()
        self.worker.confirm_time(self.wall.return_value)
        x.OFFROAD.write_bytes(b"1")
        x.save_cache(x.CACHE, int(self.wall.return_value) - x.MAX_AGE + 1 if case == "expired" else int(self.wall.return_value)-300, BODY)
        if case == "recovery":
          x.PENDING.touch()
        self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
        self.parked_tick(0)
        if case == "onroad":
          x.OFFROAD.write_bytes(b"0")
        if case == "clock":
          self.wall.return_value += 100
        self.parked_tick(2)
        self.parked_tick(2)
        self.assertEqual(self.port.writes.count("AT+QGPS?"), 2 if case in ("running", "recovery") else 1)
        self.assertFalse(any("=" in cmd for cmd in self.port.writes))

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

  def receiver(self, *, real_at=False):
    # Run the real native startup function with mock DIAG, IPC and AT layers.
    spec = importlib.util.spec_from_file_location("receiver_test", Path(__file__).with_name("qcomgpsd.py"))
    rx = importlib.util.module_from_spec(spec)
    self.device = Mock()
    self.device.get_device_type.return_value = "tizi"
    msg = Mock()
    cereal = NS(messaging=msg, log=Mock())
    self.enterContext(patch("openpilot.cereal", cereal, create=True))
    self.enterContext(patch.dict(sys.modules, {
      "openpilot.cereal": cereal, "openpilot.cereal.messaging": msg,
      "openpilot.common.gpio": Mock(), "openpilot.common.hardware.comma.pins": Mock(),
      "openpilot.common.swaglog": NS(cloudlog=self.log),
      "openpilot.common.utils": NS(retry=lambda **options: lambda f: f),
      "openpilot.common.hardware": NS(HARDWARE=self.device),
      "openpilot.system.qcomgpsd.xtra": x, "openpilot.system.qcomgpsd.modemdiag": Mock(),
    }))
    spec.loader.exec_module(rx)
    self.assertIs(rx.messaging, msg)
    if real_at:
      rx.AT_LOCK = str(x.CACHE.parent / "at.lock")
      serial = Mock()
      serial.write.side_effect = self.port.write
      serial.readline.side_effect = self.port.readline
      rx.Serial = Mock(return_value=nullcontext(serial))
    else:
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

  def test_binary_svpoly_v2_flags_are_independent(self):
    rx = self.receiver()
    def packet(flags):
      payload = rx.pack("<BHbBH", 2, 19, 0, flags, 71).ljust(259, b"\0")
      size = len(payload) + 12
      return rx.DIAG_LOG_F, rx.pack("<BHHHQ", 0, size, size, rx.LOG_GNSS_OEMDRE_SVPOLY_REPORT, 1) + payload

    rx.wait_for_modem = Mock()
    rx.setup_quectel = Mock()
    rx.messaging.new_message.side_effect = lambda *a, **kw: NS(qcomGnss=NS(init=Mock(), drSvPoly=NS()))
    rx.ModemDiag.return_value.recv.side_effect = map(packet, range(256))
    with patch.dict(sys.modules, {"openpilot.system.qcomgpsd.health": NS(GnssHealth=lambda log: self.obs)}):
      with self.assertRaises(StopIteration):
        rx.main()
    sent = rx.messaging.PubMaster.return_value.send.call_args_list
    self.assertEqual(len(sent), 256)
    for flags, call in enumerate(sent):
      self.assertEqual(call.args[0], "qcomGnss")
      poly = call.args[1].qcomGnss.drSvPoly
      self.assertEqual((poly.svId, poly.iode), (19, 71))
      bits = (poly.hasPosition, poly.hasIono, poly.hasTropo, poly.hasElevation, poly.polyFromXtra, poly.hasSbasIono)
      self.assertEqual(bits, tuple(bool(flags & (1 << k)) for k in range(6)))
    self.assertEqual(self.obs.orbit_snapshot, {"poly_reports": "256", "poly1_s": "0.00", "poly_sv": "1", "xtra_sv": "1"})

  def test_first_fix_orbit_provenance_is_frozen(self):
    def orbit(t, sv, xtra=False, position=True):
      self.mono.return_value = self.obs.start + t
      self.obs.orbit(NS(svId=sv, hasPosition=position, polyFromXtra=xtra, iode=71))

    self.assertEqual(self.obs.orbit_snapshot, {"poly_reports": "0"})
    orbit(1., 0, True)
    orbit(2., 19, True, False)
    self.assertNotIn("poly1_s", self.obs.orbit_snapshot)
    orbit(241.2, 19)
    self.assertEqual(self.obs.orbit_snapshot["xtra_sv"], "0")
    orbit(340.16, 78, True)
    orbit(340.16, 77)
    orbit(341., 19, True)
    self.obs.position(self.bad)
    self.assertNotIn("poly4_s", self.obs.orbit_snapshot)
    orbit(576.79, 17)
    self.mono.return_value += .11
    self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 0, "u_NumGpsSvsUsed": 2, "u_NumGloSvsUsed": 2, "u_NumBdsSvsUsed": 0})
    self.obs.position(self.good)
    orbit(594.89, 22, True)
    self.assertEqual(self.obs.orbit_snapshot, {"poly_reports": "7", "poly_sv": "4", "xtra_sv": "2", "poly1_s": "241.20",
                                               "poly4_s": "576.79", "used_fix": "2/2/0"})
    self.assertIn("poly4_s=576.79", self.obs.diagnostics())

  def test_measurement_deltas_need_continuity_and_fresh_peaks_expire(self):
    def observe(source, t, n, fresh=True):
      sv = self.satellite(1)
      sv.measurementStatus.freshMeasurementIndicator = fresh
      sv.gpsParityErrorCount = sv.glonassHemmingErrorCount = n
      self.mono.return_value = self.obs.start + t
      self.obs.measurement(NS(source=source, sv=[sv, sv]))

    observe("gps", 1., 10)
    observe("glonass", 1.6, 4)
    self.assertEqual(self.obs.orbit_snapshot, {"fresh_peak": "1", "poly_reports": "0"})
    observe("gps", 2., 13, False)
    observe("glonass", 2.6, 6)
    self.assertEqual(self.obs.orbit_snapshot["fresh_peak"], "1")
    observe("gps", 2.7, 0)
    observe("glonass", 3., 255)
    observe("glonass", 4., 100)
    observe("gps", 6., 200)
    observe("gps", 7., 65535)
    observe("gps", 8., 500)
    self.obs.position(self.good)
    observe("gps", 9., 600)
    self.assertEqual(self.obs.orbit_snapshot, {"fresh_peak": "2", "gps_err": "3", "glo_err": "2", "poly_reports": "0"})

  def test_route_18e_distinguishes_orbit_provenance_first_fix_and_late_use(self):
    def orbit(t, sv, xtra=True, position=True):
      self.mono.return_value = self.obs.start + t
      self.obs.orbit(NS(svId=sv, hasPosition=position, polyFromXtra=xtra, iode=11))

    def position(t, gps, glo, bds, valid=True):
      self.mono.return_value = self.obs.start + t
      self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2451, "u_NumGpsSvsUsed": gps, "u_TotalGpsSvs": 10,
                             "u_NumGloSvsUsed": glo, "u_NumBdsSvsUsed": bds})
      self.obs.position(self.good if valid else self.bad)

    orbit(.1, 17, position=False)
    orbit(.2, 33)
    self.assertEqual(self.obs.evidence_snapshot, {})
    svs = (65, 66, 67, 68, 69, 70, 71, 73, 75, 78, 79, 80, 82, 84, 85, 88)
    for _ in range(4):
      for n in svs:
        orbit(.21, n)
    # Tracking nine GPS satellites is not a position or evidence of GPS use.
    self.obs.measurement(NS(source="gps", sv=[self.satellite(i) for i in range(1, 10)]))
    position(95.6, 0, 4, 0)
    first = self.obs.evidence_snapshot
    self.assertEqual(first, {"glo_poly_s": "0.21", "glo_poly_sv": "16", "glo_xtra_sv": "16", "glo_used_s": "95.60",
                             "gps_poly_sv": "0", "gps_xtra_sv": "0", "bds_poly_sv": "0", "bds_xtra_sv": "0"})
    self.assertEqual(self.obs.orbit_snapshot["used_fix"], "0/4/0")
    self.assertIn("glo_used_s=95.60", self.log.info.call_args.args[0])
    position(100., 3, 4, 1, valid=False)
    position(110., 11, 4, 255)
    orbit(225.45, 74, False)
    position(363.5, 0, 5, 0)
    self.assertEqual(self.obs.evidence_snapshot, first)
    orbit(365., 17, False)
    orbit(366., 17, True)
    position(367., 1, 5, 0)
    position(368., 2, 5, 1)
    self.assertEqual(self.obs.evidence_snapshot, {**first, "gps_poly_s": "365.00", "gps_used_s": "367.00", "bds_used_s": "368.00"})
    self.assertEqual(self.obs.orbit_snapshot["used_fix"], "0/4/0")
    self.assertEqual([c.args[0] for c in self.log.info.call_args_list if c.args[0].startswith("EG25 used:")],
                     ["EG25 used: gps_used_s=367.00", "EG25 used: bds_used_s=368.00"])

  def test_per_system_orbits_count_distinct_then_first_xtra_once(self):
    for sv, xtra in ((1, False), (32, False), (32, True), (32, True), (96, False), (201, True), (237, False), (238, True)):
      self.obs.orbit(NS(svId=sv, hasPosition=True, polyFromXtra=xtra, iode=11))
    e = self.obs.evidence_snapshot
    self.assertEqual([(e[k+"_poly_sv"], e[k+"_xtra_sv"]) for k in ("gps", "glo", "bds")],
                     [("2", "1"), ("1", "0"), ("2", "1")])
    for source, week in ((4, 2451), (2, 65535)):
      self.obs.raw_position({"u_PosSource": source, "w_GpsWeekNumber": week, "u_NumGpsSvsUsed": 4})
      self.obs.position(self.good)
    self.assertNotIn("gps_used_s", self.obs.evidence_snapshot)

  def test_gps_raw_changes_preserve_high_bit_and_exact_signed_steps(self):
    def sample(value, step=1.):
      self.mono.return_value += step
      sv = self.satellite(10)
      sv.measurementStatus.freshMeasurementIndicator = False
      sv.gpsParityErrorCount = value
      self.obs.measurement(NS(source="gps", sv=[sv]))

    sample(63)
    self.assertNotIn("gps_up", self.obs.evidence_snapshot)
    sample(511)
    sample(255)
    sample(511)
    sample(510)
    sample(65535)
    sample(254)
    sample(510, 3.)
    self.obs.position(self.good)
    sample(254)
    self.assertEqual(self.obs.orbit_snapshot["gps_err"], "704")
    self.assertEqual(self.obs.evidence_snapshot, {"gps_up": "2", "gps_down": "2", "gps_p256": "1", "gps_m256": "1"})

  def test_dr_parity_is_a_fresh_tracked_gps_row_ratio(self):
    def row(n, good, fresh=True, track=True):
      sv = self.satellite(n, track=track, tentative=True)
      sv.goodParity = good
      sv.measurementStatus.freshMeasurementIndicator = fresh
      return sv
    self.dr_report(1., 0, [row(3, None), row(4, True, fresh=False), row(5, True, track=False), row(0, True)])
    self.dr_report(2., 1, [row(65, True)])
    self.assertNotIn("parity_total", self.obs.evidence_snapshot)
    for i in range(85):
      self.dr_report(11.+i, 0, [row(1+j, 5*i+j < 189) for j in range(5)])
    self.obs.position(self.good)
    self.dr_report(99., 0, [row(1, True)])
    self.assertEqual(self.obs.evidence_snapshot, {"parity_good": "189", "parity_total": "425"})
    self.assertEqual(self.obs.signal_snapshot["dr_gps_usable"], "0")
    self.assertIn("parity_total=425", self.obs.diagnostics())

  def test_binary_position_reports_preserve_native_filters(self):
    rx = self.receiver()
    fmt, fields = parse_struct(position_report)
    def packet(source, week, quality):
      values = {"u_PosSource": source, "w_GpsWeekNumber": week, "q_FltVdop": quality,
                "u_FailureCode": 64 if source else 0, "u_NumGpsSvsUsed": 6, "u_TotalGpsSvs": 11,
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
    self.assertEqual((self.obs.first_source1, self.obs.first_source2, self.obs.first_valid_s), (0., 0., 0.))
    fixes = [c.args[0] for c in self.log.info.call_args_list if "first fix boot=" in c.args[0]]
    self.assertEqual(len(fixes), 1)
    self.assertIn("pos=2 invalid=1 raw=5 drop_src=2 drop_week=1", fixes[0])
    self.assertIn("last_drop_src=0", fixes[0])
    self.assertIn("src=0:1,1:1,2:3,3:0,4:0,8:0,other:0", fixes[0])
    self.assertIn("raw_code_counts=64:4,0:1", fixes[0])
    self.assertIn("raw_code2_counts=64:3", fixes[0])
    self.assertIn("raw_code2=64 used2=6/4/1", fixes[0])
    self.assertIn("code64_valid=1 code64_invalid=1 code64_filtered=2 losses=0", fixes[0])
    self.assertEqual([c.args[1].gpsLocation.verticalAccuracy for c in sent], [500, 7])
    self.assertTrue(all(c.args[1].gpsLocation.unixTimestampMillis == (315964800 + 2400 * 604800 - 18) * 1000 for c in sent))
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
    self.assertIn(f"rx_week={week} week_shift=? tow_ms={tow+125} unc_u32=37", line)
    self.assertIn("clock_src=3 gps_minus_wall_ms=125 raw_delta_ms=125", line)
    self.mono.return_value += 6
    self.assertIn("rx_clock=unavailable", self.obs.raw_summary())

  def test_observed_week_rollover_only_changes_diagnostics(self):
    self.wall.return_value = 315964800 + 2450 * 604800 + 221408.4 - 18 - .136
    clock = NS(gpsWeek=1426, gpsMilliseconds=221408400, gpsClockTimeUncertaintyMs=1125060725,
               gpsLeapSeconds=18, gpsLeapSecondsUncertainty=0, gpsClockSource=11)
    raw = {"u_PosSource": 2, "w_GpsWeekNumber": 2450, "u_FailureCode": 64}
    self.obs.receiver_clock(clock)
    self.assertIn("gps_minus_wall_ms=? raw_delta_ms=-619315199864", self.obs.diagnostics())
    self.obs.raw_position(raw)
    self.obs.position(self.good)
    line = self.log.info.call_args.args[0]
    self.assertIn("rx_week_raw=1426 rx_week=2450 week_shift=+1024", line)
    self.assertIn("unc_u32=1125060725 unc_f32=143.06429 clock_src=11", line)
    self.assertIn("gps_minus_wall_ms=136 raw_delta_ms=-619315199864", line)
    self.assertEqual((clock.gpsWeek, clock.gpsClockTimeUncertaintyMs, raw["w_GpsWeekNumber"]), (1426, 1125060725, 2450))
    self.assertEqual(self.obs.clock_sample[1], 1426)
    self.assertTrue(self.good.hasFix)
    self.mono.return_value += 5.1
    self.obs.receiver_clock(clock)
    self.assertIn("rx_week=1426 week_shift=?", self.obs.diagnostics())
    self.obs.raw_position(raw)
    self.obs.position(self.bad)
    self.assertIn("rx_week=1426 week_shift=?", self.obs.diagnostics())
    clock.gpsLeapSecondsUncertainty = 1
    self.obs.receiver_clock(clock)
    self.obs.raw_position(raw)
    self.obs.position(self.good)
    self.assertIn("gps_minus_wall_ms=? raw_delta_ms=?", self.obs.diagnostics())

  def test_week_shift_must_match_both_clock_and_fix(self):
    cycle = 1024 * 604800000
    self.assertEqual(h.clock_display(2450, 25, 2450), (2450, 25, "0"))
    self.assertEqual(h.clock_display(3474, cycle - 5000, 2450), (2450, -5000, "-1024"))
    for delta, ref in [(-cycle + 5001, 2450), (-cycle, None), (-cycle, 2449), (cycle, 2450), ("?", 2450)]:
      self.assertEqual(h.clock_display(1426, delta, ref), (1426, "?", "?"))

  def test_uncertainty_is_a_bit_view_not_a_conversion(self):
    self.assertEqual(h.float_view(0), "0")
    self.assertEqual(h.float_view(0x3f800000), "1")
    for n in (-1, 0x7f800000, 0x7fc00000, 0xffffffff, 1 << 32):
      self.assertEqual(h.float_view(n), "?")

  def test_unknown_clock_and_unknown_used_are_not_fix_data(self):
    self.obs.receiver_clock(NS(gpsWeek=65535, gpsMilliseconds=0, gpsClockTimeUncertaintyMs=0xffffffff,
                               gpsLeapSeconds=255, gpsLeapSecondsUncertainty=255, gpsClockSource=0))
    self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2450, "u_NumGpsSvsUsed": 255,
                           "u_NumGloSvsUsed": 10, "u_TotalGloSvs": 7})
    line = self.obs.raw_summary()
    self.assertIn("unc_u32=4294967295 unc_f32=?", line)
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
    self.assertIn("raw_code=9 used=5/1/0", line)
    self.assertIn("raw_code2=2 used2=2/1/0 age2_s=3.0", line)

  def fix_edges(self):
    return [c.args[0] for c in self.log.info.call_args_list if c.args[0].startswith("EG25 health: fix ")]

  @staticmethod
  def satellite(n, *, timed=True, bad=False, tentative=False, flagged=False, track=True):
    status = NS(satelliteTimeIsKnown=timed, measurementNotUsable=bad, tentativeMeasurement=tentative,
                multipathIndicator=flagged, imdJammingIndicator=flagged, lteB13TxJammingIndicator=flagged)
    return NS(svId=n, observationState=NS(raw=5 if track else 1), carrierNoise=3000, measurementStatus=status)

  def test_satellite_flags_milestones_and_first_fix_snapshot(self):
    sat = self.satellite
    self.mono.return_value += 1
    self.obs.measurement(NS(source="gps", sv=[sat(1, timed=False), sat(2, track=False)]))
    self.mono.return_value += 1
    self.obs.measurement(NS(source="gps", sv=[sat(1), sat(2, bad=True), sat(3, tentative=True), sat(4, flagged=True)]))
    self.mono.return_value += 1
    self.obs.measurement(NS(source="glonass", sv=[sat(1), sat(2)]))
    self.obs.position(self.good)
    lines = [c.args[0] for c in self.log.info.call_args_list]
    self.assertIn("track_s=1.0 known_s=2.0 four_s=3.0", lines[-1])
    self.assertIn("sv_tracked=6 sv_known=6 sv_candidates=4 sv_blocked=2 sv_flagged=1 peak_candidates=4", lines[-1])
    self.assertIn("source=gps flags=1:TK-----,2:TKX----,3:TK-P---,4:TK--MIL", lines[-3])
    self.assertIn("source=glonass flags=1:TK-----,2:TK-----", lines[-2])
    self.assertFalse(any("latitude" in line or "longitude" in line for line in lines))

  def dr_report(self, t, source, sv, resets=10):
    self.mono.return_value = self.obs.start + t
    self.obs.receiver_clock(NS(source=NS(raw=source), sv=sv, clockResets=resets, gpsWeek=2451, gpsMilliseconds=0,
                               gpsClockTimeUncertaintyMs=0, gpsLeapSeconds=18, gpsLeapSecondsUncertainty=0, gpsClockSource=2))

  def test_dr_search_verify_alone_does_not_start_native_tracking(self):
    # Recreate the timing of route 18d: DR has SBAS carrier readings while
    # both regular measurement sources are still in search.
    searching = self.satellite(3, track=False)
    searching.carrierNoise = 0
    self.mono.return_value += 1
    for source in ("gps", "glonass"):
      self.obs.measurement(NS(source=source, sv=[searching]))
    sbas = self.satellite(33)
    sbas.observationState.raw = 2
    sbas.measurementStatus.freshMeasurementIndicator = True
    self.dr_report(12.84, 6, [sbas])
    sbas.measurementStatus.freshMeasurementIndicator = False
    self.dr_report(20., 6, [sbas])
    before = self.obs.signal_snapshot
    self.assertEqual((before["gps_search_s"], before["glo_search_s"]), ("1.00", "1.00"))
    self.assertEqual((before["dr_sbas_verify_s"], before["dr_sbas_signal_s"]), ("12.84", "12.84"))
    self.assertEqual([before["dr_sbas_"+k] for k in ("rows", "fresh", "usable")], ["2", "1", "0"])
    self.assertNotIn("dr_sbas_track_s", before)
    self.assertNotIn("dr_gps_rows", before)
    gps = self.satellite(3)
    gps.measurementStatus.freshMeasurementIndicator = True
    self.dr_report(68.19, 0, [gps])
    self.assertNotIn("track_s", self.obs.acquisition.milestones)
    self.assertIsNone(self.obs.tracking_since)
    self.mono.return_value = self.obs.start + 68.6
    self.obs.measurement(NS(source="gps", sv=[gps]))
    self.dr_report(70.99, 1, [gps])
    self.dr_report(78.02, 2, [sbas])
    self.mono.return_value = self.obs.start + 78.7
    self.obs.position(self.good)
    snap = self.obs.signal_snapshot
    self.assertNotIn("dr_gps_rows", before)
    self.assertEqual((snap["gps_track_s"], snap["dr_gps_track_s"], snap["dr_glo_usable_s"]), ("68.60", "68.19", "70.99"))
    self.assertEqual(snap["dr_bds_verify_s"], "78.02")
    self.assertNotIn("gps_verify_s", snap)
    self.assertIn("dr_sbas_counts=2/1/0", self.log.info.call_args.args[0])
    self.assertIn("track_s=68.6", self.log.info.call_args.args[0])
    self.dr_report(80., 2, [gps], resets=11)
    self.obs.measurement(NS(source="glonass", sv=[gps]))
    self.assertIs(self.obs.signal_snapshot, snap)
    self.assertEqual(snap["reset_delta"], "0")
    self.assertIn("reset_delta=1", self.obs.diagnostics())
    self.assertNotIn("dr_bds_track_s", snap)
    self.assertNotIn("glo_track_s", snap)

  def test_dr_fresh_is_not_equivalent_to_tracked_and_usable(self):
    self.dr_report(1., 0, [])
    self.assertEqual(self.obs.signal_snapshot["dr_gps_rows"], "0")
    self.assertNotIn("dr_glo_rows", self.obs.signal_snapshot)
    sat = self.satellite
    sv = [sat(1), sat(2, tentative=True), sat(3, bad=True), sat(4, track=False), sat(5), sat(6)]
    for v in sv:
      v.measurementStatus.freshMeasurementIndicator = v.svId != 5
    sv[0].carrierNoise = 0
    self.dr_report(2., 1, sv[:5])
    self.assertNotIn("dr_glo_usable_s", self.obs.signal_snapshot)
    self.dr_report(3., 1, sv[5:])
    self.dr_report(4., 3, sv)
    self.dr_report(5., 1, [NS()], resets=11)
    snap = self.obs.signal_snapshot
    self.assertEqual(snap["reset_delta"], "1")
    self.assertEqual((snap["dr_glo_rows"], snap["dr_glo_fresh"], snap["dr_glo_usable"]), ("6", "5", "1"))
    self.assertEqual((snap["dr_glo_track_s"], snap["dr_glo_usable_s"]), ("2.00", "3.00"))
    self.assertFalse(any("unknown" in k for k in snap))
    self.assertEqual(self.obs.position_count, 0)
    self.assertFalse(h.PENDING.exists())

  def test_dr_clock_resets_use_a_baseline_and_invalidate_delta_on_decrease(self):
    for invalid in (None, -1, 0xffffffff):
      self.dr_report(0., 4, [], invalid)
      self.assertNotIn("reset_first", self.obs.signal_snapshot)
    self.dr_report(1., 0, [], 22)
    self.assertNotIn("reset_delta", self.obs.signal_snapshot)
    self.dr_report(1., 6, [], 22)
    self.assertEqual(self.obs.signal_snapshot["reset_delta"], "0")
    self.dr_report(2., 1, [], 24)
    self.dr_report(2., 2, [], 24)
    self.assertEqual(self.obs.signal_snapshot["reset_delta"], "2")
    self.dr_report(3., 0, [], 0)
    self.dr_report(4., 1, [], 1)
    snap = self.obs.signal_snapshot
    self.assertEqual((snap["reset_first"], snap["reset_last"], snap["reset_breaks"]), ("22", "1", "1"))
    self.assertNotIn("reset_delta", snap)

  def test_stale_or_malformed_satellites_do_not_create_milestones(self):
    rows = [self.satellite(1), self.satellite(2), self.satellite(2)]
    self.obs.measurement(NS(source="gps", sv=rows))
    self.mono.return_value += 3
    self.obs.measurement(NS(source="glonass", sv=rows))
    rows[0].measurementStatus = NS()
    self.obs.measurement(NS(source="glonass", sv=rows))
    self.obs.position(self.good)
    self.assertTrue(self.obs.first_fix)
    self.assertIn("four_s=? sv_snapshot=unavailable peak_candidates=2", self.log.info.call_args.args[0])

  def test_progress_distinguishes_candidates_from_published_fix_and_loss(self):
    self.assertIn("sv_stage=unavailable", self.obs.progress(20))
    for tick, sv, stage in ((21, [self.satellite(1, track=False)], "searching"),
                            (22, [self.satellite(1, timed=False)], "waiting_sv_time"),
                            (23, [self.satellite(1)], "few_candidates"),
                            (24, [self.satellite(i) for i in range(4)], "four_or_more")):
      self.mono.return_value = tick
      self.obs.measurement(NS(source="gps", sv=sv))
      self.assertIn(f"position_state=no_position sv_stage={stage}", self.obs.progress(tick))
    self.assertFalse(self.obs.first_fix)
    self.mono.return_value = 25
    self.obs.position(self.bad)
    self.assertIn("position_state=invalid sv_stage=four_or_more since_four_s=1.0", self.obs.progress(25))
    self.mono.return_value = 26
    self.obs.position(self.good)
    self.assertIn("position_state=first_fix sv_stage=four_or_more since_four_s=2.0", self.log.info.call_args.args[0])
    self.mono.return_value = 33
    self.obs.measurement(self.track)
    self.assertIn("position_state=no_position sv_stage=unavailable", self.fix_edges()[-1])
    self.obs.position(self.good)
    self.assertIn("position_state=restored", self.fix_edges()[-1])
    self.assertFalse(h.PENDING.exists())

  def test_compare_fixes_does_not_guess_missing_fields(self):
    def record(seconds, suffix="", key="msg$s"):
      return json.dumps({key: f"EG25 health: first fix boot=500.0s receiver={seconds}s first2_s=2.0 {suffix}"})
    rows = list(compare_fixes.fixes(["{", record(419.6), record(8.3, key="msg"), record("bad")]))
    self.assertEqual(len(rows), 2)
    text = compare_fixes.compare(rows)
    self.assertIn("接收至定位(s) | 8.3 | 419.6", text)
    self.assertIn("候選 | ? | ?", text)
    rows.extend(compare_fixes.fixes([record(33, "sv_candidates=4"), record(220, "sv_candidates=1")]))
    text = compare_fixes.compare(rows)
    self.assertIn("接收至定位(s) | 33 | 220", text)
    self.assertIn("候選 | 4 | 1", text)
    self.assertIn("沒有", compare_fixes.compare([]))

  def test_fix_loss_once_per_invalid_run_not_during_startup(self):
    self.obs.position(self.bad)
    self.obs.position(self.good)
    self.assertEqual(self.fix_edges(), [])
    for _ in range(8):
      self.mono.return_value += 1.
      self.obs.position(self.bad)
    self.wall.return_value += 86400
    self.mono.return_value += 1.
    self.obs.position(self.good)
    self.obs.position(self.good)
    lost, restored = self.fix_edges()
    self.assertIn("fix lost boot=21.0s reason=invalid", lost)
    self.assertIn("fix restored boot=29.0s duration_s=8.0 valid_gap_s=9.0 invalid_run=8 losses=1", restored)
    self.assertEqual((self.obs.invalid_count, self.obs.good_run), (9, 2))
    self.assertFalse(h.PENDING.exists())

  def test_filtered_packets_are_not_interruptions_or_recoveries(self):
    self.obs.position(self.good)
    for _ in range(2):
      for source in (4, 8, 2):
        self.mono.return_value += .25
        self.obs.raw_position({"u_PosSource": source, "w_GpsWeekNumber": 2450, "u_FailureCode": 64})
      self.obs.position(self.bad)
      self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 65535, "u_FailureCode": 64})
      self.mono.return_value += 1.
      self.obs.raw_position({"u_PosSource": 2, "w_GpsWeekNumber": 2450, "u_FailureCode": 0})
      self.obs.position(self.good)
    self.assertEqual(len(self.fix_edges()), 4)
    self.assertIn("invalid_run=1 losses=2", self.fix_edges()[-1])
    self.assertIn("code64_valid=0 code64_invalid=2 code64_filtered=6 losses=2", self.obs.diagnostics())
    self.assertFalse(h.PENDING.exists())

  def test_missing_positions_and_recovery_preserve_assistance_policy(self):
    self.obs.position(self.good)
    self.mono.return_value += 5.
    self.obs.measurement(self.track)
    self.assertEqual(self.fix_edges(), [])
    self.mono.return_value += 1.
    self.obs.measurement(self.track)
    self.obs.measurement(self.track)
    self.obs.position(self.bad)
    self.mono.return_value += 2.
    self.obs.position(self.good)
    lost, restored = self.fix_edges()
    self.assertIn("fix lost boot=25.0s reason=no_position detected_boot=26.0s", lost)
    self.assertIn("fix restored boot=28.0s duration_s=3.0 valid_gap_s=8.0 invalid_run=1", restored)
    self.assertFalse(h.PENDING.exists())
    self.mono.return_value += 10.
    self.obs.position(self.good)
    self.assertEqual(len(self.fix_edges()), 4)
    self.assertIn("reason=no_position detected_boot=38.0s", self.fix_edges()[2])
    self.assertIn("duration_s=5.0 valid_gap_s=10.0 invalid_run=0 losses=2", self.fix_edges()[3])
    self.assertEqual(self.obs.good_run, 1)
    self.log.warning.assert_not_called()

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
    self.assertNotIn("data", self.port.writes)
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRADATA=") for cmd in self.port.writes))
    self.assertNotIn("time_inject=OK", str(self.log.info.call_args_list))

  def test_time_ack_and_failed_readback_do_not_send_time_again(self):
    self.port.verify = '+QGPSXTRADATA: 0,"1980/01/05,19:00:00"'
    attempts, sleep = self.startup_with_time_replies(["OK"], current=False)
    sleep.assert_not_called()
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 4)
    self.assertIsNotNone(x.pending_receipt())
    self.assertEqual(self.port.writes.count(f'AT+QGPSXTRADATA="{x.RAM}"'), 1)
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
    x.NTP_SYNC.touch()
    with patch.object(x, "_with_modem", side_effect=BlockingIOError):
      rx.setup_quectel(Mock())
    self.assertIn("time_inject=busy attempts=0", str(self.log.info.call_args_list))
    self.assertFalse(any(cmd.startswith("AT+QGPSXTRATIME=") for cmd in self.port.writes))
    self.assertEqual(self.port.writes.count("AT+QGPS=1"), 1)

  def test_time_unknown_delivery_not_retried(self):
    rx = self.receiver()
    x.NTP_SYNC.touch()
    self.port.validity = GOOD
    read = self.port.readline
    def reply_or_timeout(*args):
      if self.port.writes[-1].startswith("AT+QGPSXTRATIME="):
        self.mono.return_value += .15
        return b""
      return read(*args)
    with patch.object(self.port, "readline", side_effect=reply_or_timeout):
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

  def test_native_terminal_capture_does_not_change_commands_or_result(self):
    rx = self.receiver(real_at=True)
    outport = 'AT+QGPSCFG="outport","usbnmea"'
    self.port.commands[outport] = ["+CME ERROR: 405"]
    self.port.commands["AT+QGPS=1"] = ["OK"]
    with patch.object(x, "before_start", side_effect=TimeoutError):
      rx.setup_quectel(Mock())
    expected = ["AT+QGPS?", 'AT+QGPSCFG="dpoenable",0', 'AT+QGPSCFG="autogps",0', outport, "AT+QGPS=1"]
    self.assertEqual(self.port.writes, expected)
    details = x.take_startup_summary()[-1]
    self.assertEqual((details["timeout_at"], details["outport_ack"], details["start_ack"]), ("unknown", "CME_405", "OK"))
    self.port.writes.clear()
    with patch.object(x, "note_native_reply", side_effect=RuntimeError), patch.object(x, "before_start", return_value="skipped"):
      rx.setup_quectel(Mock())
    self.assertEqual(self.port.writes, expected)
    self.assertEqual(rx.at_cmd("AT+QGPS?"), "+QGPS: 0")
    x.take_startup_summary()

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
