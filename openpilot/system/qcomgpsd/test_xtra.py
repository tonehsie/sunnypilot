import datetime as dt
import email.utils
import fcntl
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openpilot.system.qcomgpsd import xtra as x

NOW = 1797750300
BODY = b"\x01\x34" + bytes(9) + (8193).to_bytes(4, "big") + bytes(8177) + b"\x12"
STAMP = dt.datetime.fromtimestamp(NOW - 300, dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
EMPTY = '+QGPSXTRADATA: 0,"1980/01/05,19:00:00"'
EPOCH = '+QGPSXTRADATA: 10080,"1980/01/05,19:00:00"'
GOOD = f'+QGPSXTRADATA: 1440,"{STAMP}"'
ROLLED = '+QGPSXTRADATA: 10080,"2007/05/06,04:00:00"'
CURRENT = '+QGPSXTRADATA: 10080,"2026/12/20,04:00:00"'
START = dt.datetime(2026, 12, 20, 4, tzinfo=dt.UTC).timestamp()
END = dt.datetime(2026, 12, 27, 4, tzinfo=dt.UTC).timestamp()


def reply(now=NOW, modified=NOW-300):
  return (f"HTTP/2 200\r\nContent-Length: {len(BODY)}\r\nContent-Type: application/octet-stream\r\n" +
          f"Date: {email.utils.formatdate(now, usegmt=True)}\r\n" +
          f"Last-Modified: {email.utils.formatdate(modified, usegmt=True)}\r\n\r\n").encode() + BODY


class Port:
  """Serial transcript only: no hardware, no GNSS control or external connections."""
  def __init__(self):
    self.writes = []
    self.lines = []
    self.validity = EMPTY
    self.verify = GOOD
    self.commands = {"AT+CGMM": ["EG25", "OK"], "AT+QGPS?": ["+QGPS: 0", "OK"],
                     "AT+QGPSXTRA?": ["+QGPSXTRA: 1", "OK"]}
    self.bad_check = False
    self.short = False

  def write(self, data):
    if data[:2] == BODY[:2]:
      if self.short:
        return 100
      self.writes.append("data")
      check = 0
      for i, byte in enumerate(data):
        check ^= byte << (0 if i % 2 else 8)
      self.lines = [f"+QFUPL: {len(data)},{0 if self.bad_check else check:x}", "OK"]
    else:
      cmd = data.decode("ascii").strip()
      self.writes.append(cmd)
      if cmd.startswith("AT+QFUPL="):
        self.lines = ["CONNECT"]
      elif cmd == "AT+QGPSXTRADATA?":
        self.lines = [self.validity, "OK"]
      elif cmd.startswith("AT+QGPSXTRADATA="):
        self.lines = list(self.commands.get(cmd, ["OK"]))
        if "OK" in self.lines:
          self.validity = self.verify
      else:
        self.lines = list(self.commands.get(cmd, ["OK"]))
    return len(data)

  def readline(self):
    return (self.lines.pop(0) + "\r\n").encode()


class TestAssistancePort(unittest.TestCase):
  def setUp(self):
    self.master, slave = os.openpty()
    self.addCleanup(os.close, self.master)
    self.addCleanup(os.close, slave)
    os.set_blocking(self.master, False)
    self.enterContext(patch.object(x, "PORT", os.ttyname(slave)))
    self.port = self.enterContext(x.AssistancePort(probe=False))

  def test_stock_serial_at_exchange(self):
    self.assertGreater(x.port_inode(self.port), 0)
    os.write(self.master, b"+QGPS: 0\r\nOK\r\n")
    self.assertEqual(x.command(self.port, "AT+QGPS?"), ["+QGPS: 0"])
    self.assertEqual(os.read(self.master, 32), b"AT+QGPS?\r")

  def test_bad_line_cannot_be_treated_as_an_ack(self):
    os.write(self.master, b"OK" + b" " * 254 + b"\n")
    with self.assertRaises(TimeoutError):
      self.port.readline()

  def test_partial_write_has_a_single_timeout(self):
    with patch.object(x.os, "write", side_effect=[2, BlockingIOError()]) as write, \
         patch.object(x.select, "select", side_effect=[([], [1], []), ([], [1], []), ([], [], [])]), \
         self.assertRaises(TimeoutError):
      self.port.write(b"AT+QGPS?\r")
    self.assertEqual(bytes(write.call_args.args[1]), b"+QGPS?\r")


class TestXtra(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.path = Path(self.tmp.name) / "cache"
    self.enterContext(patch.object(x, "CACHE", self.path))
    self.enterContext(patch.object(x, "SENT", self.path.with_suffix(".sent")))
    self.enterContext(patch.object(x, "PENDING", self.path.with_suffix(".assist")))
    self.enterContext(patch.object(x, "DISABLE", self.path.with_suffix(".disabled")))
    self.enterContext(patch.object(x.time, "time", return_value=NOW))
    self.worker = x.Assistance()
    self.worker.confirm_time(NOW)
    self.port = Port()
    self.cached = NOW-300, BODY

  def test_http(self):
    self.assertEqual(x.parse_download(reply(), NOW), self.cached)
    for raw in (reply()[:-1], reply(now=NOW-60), reply(modified=NOW+100), reply(modified=NOW-86400),
                reply().replace(b"200", b"302", 1), reply().replace(b"8193", b"9000", 1),
                reply().replace(b"application/octet-stream", b"text/html"), reply().replace(b" GMT", b""), b"login required"):
      with self.assertRaises(ValueError):
        x.parse_download(raw, NOW)

  def test_cache_expiry_and_corruption(self):
    x.save_cache(self.path, *self.cached)
    self.assertEqual(x.read_cache(self.path, NOW), self.cached)
    for now in (NOW-400, NOW+86400):
      self.assertIsNone(x.read_cache(self.path, now))
    self.path.write_bytes(self.path.read_bytes()[:-1] + b"A")
    self.assertIsNone(x.read_cache(self.path, NOW))

  def test_atomic_replace_failure_keeps_backup(self):
    x.save_cache(self.path, *self.cached)
    with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
      x.save_cache(self.path, NOW, BODY)
    self.assertEqual(x.read_cache(self.path, NOW), self.cached)
    self.assertEqual(list(self.path.parent.iterdir()), [self.path])

  def test_time_before_ram_upload_then_load_and_verify(self):
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")
    events = [line.split("=")[0] for line in self.port.writes]
    self.assertEqual(events, ["AT+CGMM", "AT+QGPS?", "AT+QGPSXTRA?", "AT+QGPSXTRADATA?", "AT+QGPSXTRADATA?",
                              "AT+QGPS?", "AT+QGPSXTRATIME", "AT+QGPSXTRADATA?", "AT+QGPS?", "AT+QFUPL", "data",
                              "AT+QGPS?", "AT+QGPSXTRADATA", "AT+QGPSXTRADATA?", "AT+QFDEL"])
    self.assertEqual(self.port.writes[-1], f'AT+QFDEL="{x.RAM}"')

  def test_startup_and_parked_cleanup_only_after_upload(self):
    for starting, phase, result in ((True, "prestart", "loaded"), (False, "offroad", "pending")):
      with self.subTest(phase=phase), patch.object(x, "SENT", self.path.parent / phase):
        port = Port()
        self.assertEqual(x.prepare(port, self.cached, lambda: True, starting=starting, phase=phase), result)
        ops = [s.split("=")[0] for s in port.writes]
        self.assertNotIn("AT+QFDEL", ops[:ops.index("AT+QFUPL")])
        self.assertEqual(ops[ops.index("AT+QFUPL"):].count("AT+QFDEL"), 1)
        self.assertEqual(ops[-1], "AT+QFDEL")
        self.assertLess(ops.index("data"), ops.index("AT+QGPSXTRADATA"))

  def test_startup_ram_collision_after_time_never_loads_or_retries(self):
    self.port.validity = EPOCH
    record = x.Confirmed(*self.cached, x.decode_window([CURRENT], NOW))
    self.assertTrue(x.confirm_cache(record, NOW, None))
    write = self.port.write
    def exists(data):
      n = write(data)
      if data.startswith(b"AT+QFUPL="):
        self.port.lines = ["+CME ERROR: 407"]
      return n
    with patch.object(self.port, "write", side_effect=exists), self.assertRaisesRegex(x.ModemRejected, "407"):
      x.prepare(self.port, record, lambda: True, starting=True)
    self.assertEqual([s.split("=")[0] for s in self.port.writes if "=" in s or s == "data"], ["AT+QGPSXTRATIME", "AT+QFUPL"])
    self.assertFalse(x.SENT.exists())
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(x.read_confirmed(NOW), record)

  def test_conflicting_ram_ack_never_loads(self):
    write = self.port.write
    def conflict(data):
      n = write(data)
      if data == BODY:
        self.port.lines.insert(0, "+QFUPL: 1,ff")
      return n
    with patch.object(self.port, "write", side_effect=conflict), self.assertRaisesRegex(x.XtraError, "bad XTRA upload"):
      x.prepare(self.port, self.cached, lambda: True, starting=True)
    self.assertEqual(self.port.writes[-1], "data")

  def test_upload_timeout_stages_keep_data_guard(self):
    for stage in ("upload_connect", "upload_data", "upload_ack"):
      port = Port()
      if stage == "upload_data":
        port.write = Mock(side_effect=[len(f'AT+QFUPL="{x.RAM}",{len(BODY)},2\r'), TimeoutError()])
      port.readline = Mock(side_effect=[TimeoutError()] if stage == "upload_connect" else [b"CONNECT\r\n", TimeoutError()])
      with self.subTest(stage=stage), patch.object(x.time, "sleep") as wait, self.assertRaises(TimeoutError) as raised:
        x.upload(port, BODY)
      self.assertEqual(raised.exception.at_stage, stage)
      wait.assert_called_once_with(2.2)

  def test_unverified_probe_timeout_stays_read_only(self):
    self.port.readline = Mock(side_effect=TimeoutError())
    with patch.object(x, "DISABLE", self.path.with_suffix(".disabled")), patch.object(x, "startup_clock", return_value=None), \
         patch.object(x, "_with_modem", side_effect=lambda ready, fn, **kw: fn(self.port)) as modem:
      x.assist_start(Mock(), lambda: True)
    self.assertEqual(modem.call_count, 1)
    self.assertTrue(modem.call_args.kwargs["probe"])
    self.assertEqual(self.port.writes, ["AT+QGPSXTRADATA?"])
    summary = x.take_startup_summary()
    self.assertEqual(summary[:4], ("none", "unavailable", "failed", "TimeoutError"))
    self.assertEqual(summary[-1]["timeout_at"], "window")

  def test_startup_timeout_has_no_followup_and_records_actual_phase(self):
    x.save_cache(self.path, *self.cached)
    self.enterContext(patch.object(x, "DISABLE", self.path.with_suffix(".disabled")))
    self.enterContext(patch.object(x, "startup_clock", return_value=lambda: NOW))
    self.enterContext(patch.object(x, "_with_modem", side_effect=lambda ready, fn, **kw: fn(self.port)))
    mono = self.enterContext(patch.object(x.time, "monotonic", return_value=18.))
    for stage, cmd, ack in (("window", "AT+QGPSXTRADATA?", "unavailable"), ("time", "AT+QGPSXTRATIME=", "unconfirmed"),
                            ("load", "AT+QGPSXTRADATA=", "OK"), ("readback", "AT+QGPSXTRADATA?", "OK")):
      self.port = Port()
      log = Mock()
      readline = self.port.readline
      def stall(stage=stage, cmd=cmd, readline=readline):
        if self.port.writes[-1].startswith(cmd) and (stage != "readback" or self.port.validity == GOOD):
          mono.return_value += .25
          raise TimeoutError("private reply")
        return readline()
      with self.subTest(stage=stage), patch.object(self.port, "readline", side_effect=stall):
        x.assist_start(log, lambda: False)
        self.assertTrue(self.port.writes[-1].startswith(cmd))
        self.assertEqual(sum(s.startswith(cmd) for s in self.port.writes), 4 if stage == "readback" else 1)
        self.assertEqual(x.pending_receipt() is not None, stage == "readback")
        self.assertNotIn("private reply", str(log.mock_calls))
        self.assertIn(f"stage={stage} elapsed_ms=250", str(log.mock_calls))
        x.note_native_reply('AT+QGPSCFG="outport","usbnmea"', "+CME ERROR: 405")
        x.note_native_reply("AT+QGPS=1", "OK")
        summary = x.take_startup_summary()
        self.assertEqual(summary[:3], ("verified", ack, "pending" if stage == "readback" else "failed"))
        self.assertEqual(summary[-1], {"timeout_at": stage, "timeout_ms": "250", "outport_ack": "CME_405", "start_ack": "OK"})
        self.assertIsNone(x.take_startup_summary())

  def test_epoch_classification_does_not_match_empty_or_other_dates(self):
    self.assertEqual(x.decode_window([EPOCH], NOW), x.PLACEHOLDER)
    self.assertEqual(x.epoch_status(x.PLACEHOLDER), "placeholder_1980")
    self.assertIsNone(x.decode_window([EPOCH], None))
    self.assertIsNone(x.epoch_status(x.decode_window([EMPTY], NOW)))
    self.assertIsNone(x.epoch_status(x.decode_window([ROLLED], NOW)))
    with self.assertRaises(x.XtraError):
      x.decode_window([EPOCH, CURRENT], NOW)

  def test_mixed_replies_never_authorize_replay(self):
    record = x.Confirmed(*self.cached, x.decode_window([CURRENT], NOW))
    self.assertTrue(x.confirm_cache(record, NOW, None))
    for first, second in [(EPOCH, EMPTY), (EMPTY, EPOCH), ("ERROR", EPOCH), (EPOCH, GOOD),
                          (EPOCH, EPOCH.replace("19:00", "18:00")), (EPOCH.replace("10080", "60"), EPOCH)]:
      with self.subTest(first=first, second=second):
        port = Port()
        replies = iter([first, second])
        write = port.write
        def transient(data, port=port, replies=replies, write=write):
          if data == b"AT+QGPSXTRADATA?\r":
            port.validity = next(replies)
          return write(data)
        with patch.object(port, "write", side_effect=transient):
          x.prepare(port, record, lambda: True, starting=True)
        self.assertNotIn("data", port.writes)
        self.assertEqual(port.writes.count("AT+QGPSXTRADATA?"), 2)

  def test_paired_epoch_cannot_bootstrap_unconfirmed_expired_or_near_expiry(self):
    self.port.validity = EPOCH
    for end in (None, NOW, NOW+x.RTC_MARGIN):
      if end:
        x.CACHE.with_suffix(".confirmed").unlink(missing_ok=True)  # independent fixture
        record = x.Confirmed(*self.cached, x.Window(NOW-600, end))
        self.assertTrue(x.confirm_cache(record, NOW-10, None))
      txn = x.TimeInjection(None, "prestart")
      self.assertEqual(x.prepare(self.port, self.cached, lambda: True, starting=True, injection=txn), "time only")
      self.assertEqual((txn.ack, txn.xtra, txn.reason), ("OK", "skipped", "no_confirmed_cache"))
    self.assertNotIn("data", self.port.writes)

  def test_epoch_parked_prefers_confirmed_to_new_download_and_no_duplicate(self):
    record = x.Confirmed(*self.cached, x.decode_window([CURRENT], NOW))
    self.assertTrue(x.confirm_cache(record, NOW, None))
    self.port.validity = EPOCH
    other = (NOW-1, BODY[:-1]+b"Z")
    self.assertEqual(x.prepare(self.port, other, lambda: True, phase="offroad"), "pending")
    self.assertEqual(x.pending_receipt().data, BODY)
    self.assertTrue(x.pending_receipt().replay)
    self.port.validity = EPOCH
    self.assertEqual(x.prepare(self.port, other, lambda: True, starting=True), "time only")
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_empty_then_current_does_not_upload(self):
    replies = iter([EMPTY, GOOD])
    write = self.port.write
    def transient(data):
      if data == b"AT+QGPSXTRADATA?\r":
        self.port.validity = next(replies)
      return write(data)
    with patch.object(self.port, "write", side_effect=transient):
      self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "current")
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 2)
    self.assertNotIn("data", self.port.writes)

  def test_readback_rejected_then_current_does_not_rewrite(self):
    write = self.port.write
    def transient(data):
      result = write(data)
      if data == b"AT+QGPSXTRADATA?\r" and self.port.writes.count("AT+QGPSXTRADATA?") == 4:
        self.port.lines = ["+CME ERROR: 516"]
      return result
    with patch.object(self.port, "write", side_effect=transient), patch.object(x.time, "sleep") as wait:
      with self.assertRaises(x.ModemRejected):
        x.prepare(self.port, self.cached, lambda: True, starting=True)
      self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 4)
      self.assertIsNone(x.read_confirmed(NOW))
      item = x.pending_receipt()
      self.assertIsNotNone(item)
      with patch.object(x.time, "monotonic", return_value=item.due_ms/1000), patch.object(x.time, "time", return_value=NOW+2), \
           patch.object(x, "_with_modem", side_effect=lambda ready, fn, **kw: fn(self.port)):
        self.worker.tick(lambda: True, lambda: False, Mock())
    wait.assert_not_called()
    self.assertIsNotNone(x.read_confirmed(NOW+2))
    self.assertEqual(self.port.writes.count("AT+QGPSXTRADATA?"), 5)
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertEqual(self.port.writes.count(f'AT+QGPSXTRADATA="{x.RAM}"'), 1)
    self.assertEqual(sum(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes), 1)

  def test_status_retry_stops_at_timeout_or_state_change(self):
    for exc, expected in [(TimeoutError, 1), (x.ModemRejected, 2), (x.XtraError, 1)]:
      with self.subTest(exc=exc), patch.object(x, "command", side_effect=exc) as read, self.assertRaises(exc):
        x.read_window(self.port, lambda: NOW, lambda: True, None, "prestart")
      self.assertEqual(read.call_count, expected)
    with patch.object(x, "command", side_effect=x.ModemRejected) as read, patch.object(x.time, "sleep") as wait:
      self.assertIsNone(x.read_window(self.port, lambda: NOW, lambda: not wait.called, None, "offroad"))
      self.assertEqual(read.call_count, 1)

  def test_no_injection_when_not_needed_or_unavailable(self):
    self.port.validity = GOOD
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "current")
    self.port.commands["AT+QGPSXTRA?"] = ["+QGPSXTRA: 0", "OK"]
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "disabled")
    self.port.commands["AT+QGPS?"] = ["+QGPS: 1", "OK"]
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "active")
    self.port.commands["AT+CGMM"] = ["EC25", "OK"]
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "unsupported")
    self.assertFalse(any("=" in cmd for cmd in self.port.writes))

  def test_bad_modem_reply_and_expired_data(self):
    self.assertEqual(x.validity([EMPTY], NOW), 0)
    self.assertEqual(x.validity([GOOD], NOW), 86100)
    self.assertEqual(x.validity([GOOD], NOW+86401), 0)
    with self.assertRaises(ValueError):
      x.validity(["garbage"], NOW)
    self.port.verify = EMPTY
    with self.assertRaisesRegex(ValueError, "no confirmed"):
      x.prepare(self.port, self.cached, lambda: True)

  def test_actual_eg25_week_rollover(self):
    observed = dt.datetime(2026, 12, 20, 8, 18, tzinfo=dt.UTC).timestamp()
    self.assertEqual(x.validity([ROLLED], observed), 589320)
    for stamp in (START, observed, END-1, END, END+1):
      with self.subTest(stamp=stamp):
        self.assertEqual(x.validity([ROLLED], stamp), x.validity([CURRENT], stamp))
        self.assertEqual(x.validity([ROLLED], stamp), max(0, END-stamp))
    self.port.validity = ROLLED
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "current")
    self.assertFalse(any("=" in cmd for cmd in self.port.writes))

  def test_only_one_cycle_and_within_reported_window(self):
    self.assertEqual(x.validity([ROLLED], START - 1), 0)
    self.assertEqual(x.validity([ROLLED], START + x.GPS_WEEK_CYCLE), 0)
    self.assertEqual(x.validity([ROLLED.replace("10080", "60")], START+3600), 0)
    self.assertEqual(x.validity([ROLLED.replace("10080", "0")], START), 0)
    self.assertEqual(x.validity([ROLLED.replace("2007", "2006")], START), 0)
    self.assertEqual(x.validity([CURRENT], START + x.HOUR), 167 * x.HOUR)
    self.assertEqual(x.validity([CURRENT], END+3600), 0)
    for bad in (ROLLED.replace("10080", "10081"), CURRENT.replace("2026", "2027"),
                ROLLED.replace("05/06", "02/31"), "invalid"):
      with self.subTest(bad=bad), self.assertRaises(ValueError):
        x.validity([bad], START)

  def test_rolled_readback_and_six_hour_refresh_boundary(self):
    self.port.verify = ROLLED
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "current")
    deadline = END - 6*x.HOUR
    same = deadline - 300, BODY
    changed = deadline - 300, BODY[:-1] + b"X"
    with patch.object(x.time, "time", return_value=deadline-1):
      self.assertEqual(x.prepare(self.port, changed, lambda: True), "current")
    with patch.object(x.time, "time", return_value=deadline):
      self.assertEqual(x.prepare(self.port, same, lambda: True), "already sent")
      self.port.verify = CURRENT.replace("12/20", "12/26")
      self.assertEqual(x.prepare(self.port, changed, lambda: True), "loaded")
    self.assertEqual(self.port.writes.count("data"), 2)

  def test_no_resend_after_unconfirmed_readback(self):
    self.port.verify = EMPTY
    with self.assertRaisesRegex(ValueError, "no confirmed"):
      x.prepare(self.port, self.cached, lambda: True)
    # A different mirror timestamp does not turn the same bytes into new data.
    self.assertEqual(x.prepare(self.port, (NOW, BODY), lambda: True), "pending")
    self.assertEqual(self.port.writes.count("data"), 1)
    self.assertEqual(self.port.writes.count(f'AT+QGPSXTRADATA="{x.RAM}"'), 1)

  def test_daily_refresh_requires_matching_proof_and_newer_distinct_data(self):
    old = x.Confirmed(int(START), BODY, x.Window(int(START), int(END)))
    now = int(START) + 24*x.HOUR
    fresh = now - 300, BODY[:-1]+b"N"
    self.port.validity = ROLLED
    with patch.object(x.time, "time", return_value=now) as wall:
      self.assertEqual(x.prepare(self.port, fresh, lambda: True, phase="offroad"), "current")
      self.assertTrue(x.confirm_cache(old, now, None))
      self.assertFalse(x.daily_refresh(old.window, *fresh, now-1))
      self.assertFalse(x.daily_refresh(old.window, fresh[0], BODY, now))
      self.assertFalse(x.daily_refresh(old.window, now-x.REFRESH, fresh[1], now))
      self.assertFalse(x.daily_refresh(x.Window(int(START)-60, int(END)-60), *fresh, now))
      self.assertTrue(x.daily_refresh(old.window, *fresh, now))
      self.assertEqual(x.prepare(self.port, fresh, lambda: True, starting=True), "current")
      self.assertEqual(x.prepare(self.port, fresh, lambda: True, phase="recovery", recover=True), "time refreshed")
      self.assertNotIn("data", self.port.writes)
      tx = x.TimeInjection(None, "offroad")
      self.port.verify = CURRENT.replace("12/20", "12/21")
      self.assertEqual(x.prepare(self.port, fresh, lambda: True, phase="offroad", injection=tx), "pending")
      self.assertEqual(tx.reason, "daily_refresh")
      self.assertEqual(x.read_confirmed(now), old)
      self.assertFalse(x.daily_refresh(old.window, now, BODY[:-1]+b"Z", now))
      wall.return_value += 2
      self.assertEqual(x.verify_receipt(self.port, x.pending_receipt(), lambda: True, Mock()), "loaded")
      self.assertEqual(x.read_confirmed(now).data, fresh[1])
      self.assertEqual(self.port.writes.count("data"), 1)

  def test_daily_refresh_stops_if_no_longer_parked(self):
    old = x.Confirmed(int(START), BODY, x.Window(int(START), int(END)))
    now = int(START) + 30*x.HOUR
    self.assertTrue(x.confirm_cache(old, now, None))
    self.port.validity = CURRENT
    def parked():
      return "data" not in self.port.writes
    fresh = now - 60, BODY[:-1]+b"Z"
    self.assertEqual(x.prepare(self.port, fresh, parked, clock=lambda: now, phase="offroad"), "skipped")
    self.assertIn("data", self.port.writes)
    self.assertFalse(any(s.startswith("AT+QGPSXTRADATA=") for s in self.port.writes))
    self.assertFalse(any(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes[self.port.writes.index("data"):]))
    self.assertIsNone(x.pending_receipt())
    self.assertEqual(x.read_confirmed(now), old)

  def test_daily_refresh_rechecks_age_before_modem_commit(self):
    old = x.Confirmed(int(START), BODY, x.Window(int(START), int(END)))
    now = int(START) + 30*x.HOUR
    self.assertTrue(x.confirm_cache(old, now, None))
    self.port.validity = CURRENT
    fresh = now - x.REFRESH + 1, BODY[:-1]+b"Z"
    def clock():
      return now + (1 if any(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes) else 0)
    self.assertEqual(x.prepare(self.port, fresh, lambda: True, clock=clock, phase="offroad"), "skipped")
    self.assertNotIn("data", self.port.writes)
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
    self.assertEqual(x.read_confirmed(now), old)

  def test_parked_tick_reconsiders_fresh_data_only_after_proven_replay(self):
    old = x.Confirmed(int(START), BODY, x.Window(int(START), int(END)))
    now = int(START) + 30*x.HOUR
    fresh = now - 300, BODY[:-1]+b"Z"
    log = Mock()
    for late in (False, True):
      port = Port()
      port.validity, port.verify = EPOCH, ROLLED
      with self.subTest(late=late), patch.object(x.time, "monotonic", return_value=30) as mono, \
           patch.object(x.time, "time", return_value=now) as wall, patch.object(x, "download", return_value=fresh), \
           patch.object(x, "_with_modem", side_effect=lambda ready, action, p=port, **kw: action(p)):
        x.SENT.unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)
        self.assertTrue(x.confirm_cache(old, now, None))
        if not late:
          x.save_cache(self.path, *fresh)
        worker = x.Assistance()
        worker.confirm_time(now)
        worker.tick(lambda: True, lambda: False, log)
        self.assertEqual(x.pending_receipt().data, BODY)
        mono.return_value += 2
        wall.return_value += 2
        worker.tick(lambda: True, lambda: False, log)
        self.assertIsNone(x.pending_receipt())
        self.assertEqual(port.writes.count("data"), 1)
        self.assertEqual(worker.next_check == 0, not late)
        if late:
          worker.next_fetch = 0
        worker.tick(lambda: True, lambda: True, log)
        self.assertEqual(x.pending_receipt().data, fresh[1])
        self.assertEqual(port.writes.count("data"), 2)
        self.assertEqual(x.read_confirmed(wall()), old)
        x.SENT.with_suffix(".pending").unlink()

  def test_parked_replay_handoff_is_checked_and_single_use(self):
    # Reproduce the 31.9s parked upload and 103.8s start on route 189.
    now = 1798623804
    self.port.validity = EPOCH
    self.port.verify = '+QGPSXTRADATA: 10080,"2007/05/11,20:00:00"'
    old = x.Confirmed(now-395004, BODY, x.decode_window([self.port.verify], now))
    self.assertTrue(x.confirm_cache(old, now, None))
    log = Mock()
    with patch.object(x.time, "monotonic", return_value=31.9) as mono, patch.object(x.time, "time", return_value=now-72) as wall, \
         patch.object(x, "port_inode", return_value=42), patch.object(x, "startup_clock", return_value=wall), \
         patch.object(x, "_with_modem", side_effect=lambda ready, action, **kw: action(self.port)):
      self.assertEqual(x.prepare(self.port, old, lambda: True, phase="offroad"), "pending")
      mono.return_value, wall.return_value = 34, now-69
      self.assertEqual(x.verify_receipt(self.port, x.pending_receipt(), lambda: True, log), "loaded")
      self.assertIsNone(x.pending_receipt())
      self.assertIn("remaining_s=209865", str(log.info.call_args_list))
      mono.return_value, wall.return_value = 103.8, now
      for times, ack in enumerate(("recent", "OK"), 1):
        x.assist_start(log, lambda: False)
        self.assertEqual(x.take_startup_summary(), ("verified", ack, "current", "receiver_valid", "109.7"))
        self.assertEqual(sum(s.startswith("AT+QGPSXTRATIME=") for s in self.port.writes), times)
        self.assertEqual(self.port.writes.count("data"), 1)

  def test_legacy_pending_receipt_cannot_suppress_time_injection(self):
    x.remember_sent(x.hashlib.sha256(BODY).digest())
    mono = int(x.time.monotonic()*1000)
    header = f"v1:{NOW-60}:0:0:{NOW}:{mono}:0:{mono+2000}".encode()
    x._write_cache(x.SENT.with_suffix(".pending"), header, BODY)
    item = x.pending_receipt()
    self.assertEqual((item.data, item.port_ino, item.time_ms), (BODY, 0, 0))
    x._write_cache(x.SENT.with_suffix(".recent"), header, BODY)
    self.assertIsNone(x.take_recent_ack())

  def test_replaced_port_cannot_confirm_a_transfer(self):
    old = x.Confirmed(NOW-600, BODY[:-1]+b"Q", x.Window(NOW-600, NOW+600))
    self.assertTrue(x.confirm_cache(old, NOW, None))
    with patch.object(x, "port_inode", return_value=42) as ino:
      self.assertEqual(x.prepare(self.port, self.cached, lambda: True, phase="offroad"), "pending")
      ino.return_value = 43
      self.assertEqual(x.verify_receipt(self.port, x.pending_receipt(), lambda: True, Mock()), "pending")
    self.assertEqual(x.read_confirmed(NOW), old)
    self.assertEqual(x.pending_receipt().step, 1)
    self.assertFalse(x.SENT.with_suffix(".recent").exists())

  def test_parked_ack_not_reused_if_unconfirmed_or_uncertain(self):
    def clock():
      return 15 if f'AT+QGPSXTRADATA="{x.RAM}"' in self.port.writes else 14.7
    with patch.object(x.time, "monotonic", side_effect=clock) as mono, patch.object(x, "port_inode", return_value=42) as ino:
      self.assertEqual(x.prepare(self.port, self.cached, lambda: True, phase="offroad"), "pending")
      mono.side_effect = None
      mono.return_value = 17
      self.assertEqual(x.verify_receipt(self.port, x.pending_receipt(), lambda: True, Mock()), "loaded")
      saved = x.SENT.with_suffix(".recent")
      contents = saved.read_bytes()
      old = x.read_confirmed(NOW)
      for failure in ("corrupt", "missing", "clock", "expired", "reconnected", "different_window", "unconfirmed"):
        with self.subTest(failure=failure):
          port = Port()
          port.validity = ROLLED if failure == "different_window" else GOOD
          if failure != "missing":
            saved.write_bytes(contents[:-1] if failure == "corrupt" else contents)
            saved.chmod(0o600)
          ino.return_value = 55 if failure == "reconnected" else 42
          dt_s = x.TIME_ACK_TTL - .05 if failure == "expired" else 5
          mono.return_value = 15 + dt_s
          now = NOW + dt_s + (2 if failure == "clock" else 0)
          cached = self.cached if failure == "unconfirmed" else old
          tx = x.TimeInjection(None, "prestart")
          self.assertEqual(x.prepare(port, cached, lambda: True, clock=lambda n=now: n, starting=True, injection=tx), "current")
          self.assertEqual(tx.ack, "OK")
          self.assertEqual(sum(c.startswith("AT+QGPSXTRATIME=") for c in port.writes), 1)
          self.assertFalse(saved.exists())

      for early in ("disabled", "no_time", BlockingIOError(), TimeoutError()):
        saved.write_bytes(contents)
        with patch.object(x, "before_start", return_value=early, side_effect=None if isinstance(early, str) else early):
          x.assist_start(Mock(), lambda: False)
        self.assertFalse(saved.exists())

  def test_rejected_injection_is_not_acknowledged(self):
    self.port.commands[f'AT+QGPSXTRADATA="{x.RAM}"'] = ["+CME ERROR: 501"]
    with self.assertRaisesRegex(ValueError, "rejected"):
      x.prepare(self.port, self.cached, lambda: True)
    self.assertFalse(x.SENT.exists())
    self.port = Port()
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")

  def test_clock_unverified_after_status_query(self):
    self.port.validity = ROLLED
    def ready():
      return "AT+QGPSXTRADATA?" not in self.port.writes
    self.assertEqual(x.prepare(self.port, self.cached, ready), "skipped")
    self.assertFalse(any("=" in line for line in self.port.writes))

  def test_skips_same_data_after_worker_restart(self):
    x.save_cache(self.path, *self.cached)
    def simulate(cached, ready, **kwargs):
      return x.prepare(self.port, cached, ready, **kwargs)
    self.port.verify = EMPTY
    with patch.object(x, "load_modem", side_effect=simulate):
      self.worker.tick(lambda: True, lambda: False, Mock())
      receipt = x.pending_receipt()
      before = self.port.writes.copy()
      restarted = x.Assistance()
      restarted.confirm_time(NOW)
      log = Mock()
      restarted.tick(lambda: True, lambda: False, log)
      self.assertEqual(self.port.writes, before)
      self.assertEqual(restarted.wake_at, receipt.due_ms / 1000)
      self.assertEqual(x.pending_receipt(), receipt)
    self.assertEqual(self.port.writes.count("data"), 1)

  def test_reject_incomplete_upload(self):
    self.port.bad_check = True
    with self.assertRaisesRegex(ValueError, "bad XTRA"):
      x.prepare(self.port, self.cached, lambda: True)
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)
    self.port.short = True
    with patch.object(x.time, "sleep") as wait, self.assertRaises(OSError):
      x.prepare(self.port, self.cached, lambda: True)
    wait.assert_called_once_with(2.2)
    self.assertTrue(self.port.writes[-1].startswith("AT+QFUPL="))

  def test_stop_if_started_during_upload(self):
    self.assertEqual(x.prepare(self.port, self.cached, lambda: "data" not in self.port.writes), "skipped")
    self.assertEqual(self.port.writes[-1], f'AT+QFDEL="{x.RAM}"')
    self.assertNotIn(f'AT+QGPSXTRADATA="{x.RAM}"', self.port.writes)

  def test_busy_shared_lock(self):
    serial = Mock()
    with self.path.open("w") as owner, patch.object(x, "LOCK", str(self.path)), \
         patch.object(x, "AssistancePort", serial):
      fcntl.flock(owner, fcntl.LOCK_EX)
      with self.assertRaises(BlockingIOError):
        x.load_modem(self.cached, lambda: True)
    serial.assert_not_called()

  def test_confirmed_window_outlives_download_but_not_modem_expiry(self):
    self.port.verify = ROLLED
    x.save_cache(self.path, *self.cached)
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")
    record = x.read_confirmed(NOW)
    self.assertEqual(record, x.Confirmed(*self.cached, x.Window(START, END)))
    self.assertIsNone(x.read_cache(self.path, NOW + 86400))
    self.assertEqual(x.best_cache(END - 1), record)
    self.assertIsNone(x.read_confirmed(END - 300, x.RTC_MARGIN))
    self.assertEqual(x.read_confirmed(END - 301, x.RTC_MARGIN), record)
    self.assertIsNone(x.read_confirmed(START - 1))
    x.save_cache(self.path, int(END - 1), BODY)
    self.assertIsNone(x.best_cache(END))
    self.assertEqual(x.prepare(Port(), record, lambda: True, clock=lambda: END), "skipped")

  def test_unconfirmed_file_never_used_with_rtc(self):
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True, rtc_hint=True), "skipped")
    self.assertEqual(self.port.writes, [])
    self.port.validity = CURRENT
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "current")
    self.assertIsNone(x.read_confirmed(NOW))

  def test_confirmed_cache_corruption_shared_modes_and_symlink_are_rejected(self):
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")
    path = self.path.with_suffix(".confirmed")
    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
    raw = path.read_bytes()
    for invalid in (raw[:-1], raw[:-1]+b"Z", raw.replace(b"v1:", b"v2:"), b"bad"):
      path.write_bytes(invalid)
      self.assertIsNone(x.read_confirmed(NOW))
    path.write_bytes(raw)
    path.chmod(0o644)
    self.assertIsNone(x.read_confirmed(NOW))
    path.chmod(0o600)
    path.rename(self.path)
    path.symlink_to(self.path)
    self.assertIsNone(x.read_confirmed(NOW))

  def test_failed_replacement_retains_previous_proof(self):
    self.assertEqual(x.prepare(self.port, self.cached, lambda: True), "loaded")
    old = x.read_confirmed(NOW)
    other = BODY[:-1] + b"N"
    self.port = Port()
    self.port.verify = EMPTY
    with self.assertRaisesRegex(ValueError, "no confirmed"):
      x.prepare(self.port, (NOW, other), lambda: True)
    self.assertEqual(x.read_confirmed(NOW), old)
    log = Mock()
    with patch.object(x, "_write_cache", side_effect=OSError):
      x.confirm_cache(x.Confirmed(NOW, other, x.Window(START, END)), NOW, log)
    self.assertIn("confirmed cache unavailable", str(log.warning.call_args_list))
    self.assertEqual(x.read_confirmed(NOW), old)

  def test_offline_cache_and_no_mobile_download(self):
    x.save_cache(self.path, *self.cached)
    with patch.object(x, "download") as net, patch.object(x, "load_modem", return_value="loaded") as load:
      self.worker.tick(lambda: True, lambda: False, Mock())
      self.worker.tick(lambda: True, lambda: False, Mock())
      self.worker.tick(lambda: False, lambda: True, Mock())
    net.assert_not_called()
    load.assert_called_once()

  def test_onroad_download_waits_for_parking(self):
    with patch.object(x, "download", return_value=self.cached) as net, patch.object(x, "load_modem") as load:
      self.worker.tick(lambda: False, lambda: True, Mock())
      load.assert_not_called()
      self.worker.tick(lambda: True, lambda: True, Mock())
    net.assert_called_once_with(x.URLS[0])
    load.assert_called_once()
    self.assertEqual(x.read_cache(self.path, NOW), self.cached)

  def test_short_wifi_window_wakes_deferred_download_but_not_modem(self):
    with patch.object(x.time, "monotonic", return_value=20.) as mono, patch.object(x, "download", return_value=self.cached) as fetch, \
         patch.object(x, "load_modem", return_value="current") as load:
      self.worker.confirm_time(NOW)
      self.worker.tick(lambda: False, lambda: False, Mock())
      fetch.assert_not_called()
      mono.return_value += 2
      self.worker.tick(lambda: False, lambda: True, Mock())
      self.assertEqual(x.read_cache(self.path, NOW), self.cached)
      self.assertIsNone(x.read_confirmed(NOW))
      load.assert_not_called()
      self.worker.tick(lambda: True, lambda: False, Mock())
      self.worker.tick(lambda: True, lambda: True, Mock())
    fetch.assert_called_once_with(x.URLS[0])
    load.assert_called_once()

  def test_short_window_refresh_requires_distinct_newer_data(self):
    old = x.Confirmed(*self.cached, x.Window(NOW-300, NOW+6*x.HOUR+1))
    self.assertTrue(x.confirm_cache(old, NOW, None))
    replacement = NOW-30, BODY[:-1]+b"N"
    with patch.object(x.time, "monotonic", return_value=20.) as mono, patch.object(x.time, "time", return_value=NOW) as wall, \
         patch.object(x, "download", side_effect=[(NOW-100, BODY), replacement]) as fetch, patch.object(x, "load_modem") as load:
      self.worker.confirm_time(NOW)
      for d, calls in ((0, 0), (1, 1), (301, 1), (3601, 2)):
        mono.return_value, wall.return_value = 20.+d, NOW+d
        self.worker.tick(lambda: False, lambda: True, Mock())
        self.assertEqual(fetch.call_count, calls)
        self.assertEqual(x.read_confirmed(wall()), old)
        self.assertEqual(x.read_cache(self.path, wall()), replacement if calls == 2 else None)
      load.assert_not_called()

  def test_wifi_flap_or_verified_transition_cannot_reset_failed_download_backoff(self):
    with patch.object(x.time, "monotonic", return_value=20.) as mono, patch.object(x.time, "time", return_value=NOW) as wall, \
         patch.object(x, "download", side_effect=TimeoutError) as fetch, patch.object(x, "system_time_valid", return_value=True), \
         patch.object(x, "remember_clock"), patch.object(self.worker, "checkpoint"):
      self.worker.confirm_time(NOW)
      self.worker.tick(lambda: False, lambda: True, Mock())
      self.worker.sync(lambda: True, None, Mock())
      for d, wifi in ((2, False), (4, True), (299, True), (300, True)):
        mono.return_value, wall.return_value = 20.+d, NOW+d
        self.worker.tick(lambda: False, lambda w=wifi: w, Mock())
        self.assertEqual(fetch.call_count, 2 if d == 300 else 1)

  def test_wifi_or_clock_change_in_download_preserves_previous_cache(self):
    old = NOW - 19*x.HOUR, BODY
    x.save_cache(self.path, *old)
    for clock_jump in (False, True):
      worker = x.Assistance()
      worker.confirm_time(NOW)
      wifi = Mock(side_effect=[True, clock_jump])
      with patch.object(x.time, "time", return_value=NOW) as wall:
        def transfer(_url, jump=clock_jump):
          if jump:
            wall.return_value += 60
          return NOW-10, BODY[:-1]+b"N"
        with patch.object(x, "download", side_effect=transfer) as fetch, patch.object(x, "load_modem") as load:
          worker.tick(lambda: False, wifi, Mock())
        fetch.assert_called_once()
        load.assert_not_called()
        self.assertEqual(x.read_cache(self.path, NOW), old)
        self.assertEqual(worker.clock_ok(), not clock_jump)

  def test_failed_refresh_falls_back(self):
    older = NOW - 19 * x.HOUR, BODY
    x.save_cache(self.path, *older)
    with patch.object(x, "download", side_effect=TimeoutError), patch.object(x, "load_modem") as load:
      self.worker.tick(lambda: True, lambda: True, Mock())
    self.assertEqual(load.call_args.args[0], older)
    self.assertEqual(x.read_cache(self.path, NOW), older)

  def test_clock_jump_skips_injection(self):
    x.save_cache(self.path, *self.cached)
    self.worker.verified_offset -= 600
    with patch.object(x, "load_modem") as load:
      self.worker.tick(lambda: True, lambda: False, Mock())
    load.assert_not_called()

  def test_switch_to_backup_after_backoff(self):
    with patch.object(x, "download", side_effect=TimeoutError) as fetch:
      self.worker.tick(lambda: True, lambda: True, Mock())
      self.worker.tick(lambda: True, lambda: True, Mock())
      self.worker.next_fetch = 0.
      self.worker.tick(lambda: True, lambda: True, Mock())
    self.assertEqual([args.args[0] for args in fetch.call_args_list], list(x.URLS[:2]))

  def test_download_restricts_interface_and_https(self):
    with patch.object(x.subprocess, "run", return_value=SimpleNamespace(stdout=reply())) as run:
      self.assertEqual(x.download(x.URLS[0]), self.cached)
    args = run.call_args.args[0]
    self.assertEqual(args[args.index("--interface")+1], "wlan0")
    self.assertTrue(all(url.startswith("https://") for url in x.URLS))
    self.assertNotIn("-k", args)
    self.assertNotIn("-L", args)

  def test_timed_publishes_without_waiting_for_xtra(self):
    # Exercise the actual 3X entry point with no system clock, modem or messaging writes.
    class StopLoop(Exception):
      pass
    spec = importlib.util.spec_from_file_location("timed_stub", Path(__file__).parents[1] / "timed.py")
    timed = importlib.util.module_from_spec(spec)
    device = Mock()
    gps_service = Mock()
    messaging = Mock()
    sub = messaging.SubMaster.return_value
    sub.updated = {"gpsLocation": False, "gpsLocationExternal": False}
    sub.__getitem__ = Mock(return_value=SimpleNamespace(unixTimestampMillis=NOW * 1000))
    modules = {"openpilot.cereal": SimpleNamespace(messaging=messaging), "openpilot.cereal.messaging": messaging,
               "openpilot.common.swaglog": SimpleNamespace(cloudlog=Mock()),
               "openpilot.common.gps": SimpleNamespace(get_gps_location_service=gps_service),
               "openpilot.common.params": SimpleNamespace(Params=Mock()),
               "openpilot.common.hardware": SimpleNamespace(HARDWARE=device),
               "openpilot.system.qcomgpsd.xtra": x}
    with patch.dict("sys.modules", modules), patch("openpilot.cereal", modules["openpilot.cereal"], create=True), \
         patch("threading.Thread") as thread:
      spec.loader.exec_module(timed)
      self.assertIs(timed.messaging, messaging)
      for name, gps, fail in (("tizi", "gpsLocation", False), ("tizi", "gpsLocation", True),
                               ("mici", "gpsLocation", False), ("tizi", "gpsLocationExternal", False)):
        thread.reset_mock()
        thread.return_value.start.side_effect = RuntimeError if fail else None
        device.get_device_type.return_value = name
        gps_service.return_value = gps
        sub.update.side_effect = [None, StopLoop]
        send = messaging.PubMaster.return_value.send
        send.reset_mock()
        with self.assertRaises(StopLoop):
          timed.main()
        send.assert_called_once()
        self.assertEqual(thread.return_value.start.called, name == "tizi" and gps == "gpsLocation")

      # Optional observer exceptions cannot suppress stock clock publication or UTC setting.
      gps_service.return_value = "gpsLocation"
      sub.updated["gpsLocation"] = True
      sub.logMonoTime = {"gpsLocation": x.time.monotonic_ns()}
      sub.__getitem__.return_value.hasFix = True
      sub.update.side_effect = [None, StopLoop]
      send.reset_mock()
      with patch.object(timed, "set_time") as set_utc, patch.object(timed.time, "sleep"), \
           patch.object(timed, "system_time_valid", return_value=True), \
           patch.object(x.Assistance, "provisional", side_effect=ValueError) as check, \
           patch.object(x.Assistance, "confirm_time", side_effect=ValueError) as confirm, self.assertRaises(StopLoop):
        timed.main()
      check.assert_called_once()
      confirm.assert_called_once_with(NOW)
      send.assert_called_once()
      set_utc.assert_called_once_with(dt.datetime.fromtimestamp(NOW, dt.UTC).replace(tzinfo=None))
