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
from system.qcomgpsd.test_xtra import BODY, GOOD, NOW, Port, reply


def clock_reply(data=None, code=0, stderr=b""):
  return NS(stdout=reply() if data is None else data, returncode=code, stderr=stderr)


class TestEG25(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for name in ("CACHE", "SENT", "DISABLE", "OFFROAD", "NTP_SYNC", "CLOCK_REF", "PENDING"):
      self.enterContext(patch.object(x, name, root / name))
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
      self.mono.side_effect = [20., 20., 22., 22., 24.01]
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
