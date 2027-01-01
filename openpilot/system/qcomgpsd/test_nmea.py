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

  def test_auxiliary_sentences_and_bytes_are_not_a_fix(self):
    s = n.Stream()
    self.assertEqual(s.status(30.), "no_bytes")
    s.feed(b"garbage\n", 30.1)
    self.assertEqual(s.status(30.1), "unparsed")
    batch = b"".join(frame(kind+",1,2,3") for kind in ("GNGSA", "GPGSV", "GLGSV", "GNVTG", "GNGLL", "GNZDA", "GPXYZ"))
    s.feed(batch, 32.)
    self.assertEqual((s.total, s.first_byte, s.first_fresh), (len(batch)+8, 30.1, 30.1))
    self.assertEqual(s.counts, {"GSA": 1, "GSV": 2, "GLL": 1, "ZDA": 1, "VTG": 1, "other": 1, "format": 1})
    self.assertEqual(s.status(32.), "no_position_sentence")
    self.assertIsNone(s.first)
    s.feed(frame(NO_FIX), 33.)
    self.assertEqual(s.status(33.), "searching")
    self.assertIsNone(s.claim_s)

  def test_blank_times_and_bad_checksums_are_distinct(self):
    s = n.Stream()
    s.feed(frame(GGA).replace(b"123456", b"123459") + frame("GNZDA,0")[:-4]+b"XX\r\n", 1.)
    self.assertIsNone(s.claim_s)
    s.feed(frame(GGA.replace("123456.00", ""))+frame(RMC.replace("123456.00", "")), 2.)
    self.assertEqual((s.claim_s, s.claim_q, s.claim_used), (2., 1, 8))
    self.assertIsNone(s.first)
    self.assertFalse(s.seen)
    self.assertEqual(s.counts, {"checksum": 1, "format": 1, "blank_time": 2, "GGA": 1, "RMC": 1})

  def test_overlong_suffix_and_invalid_coordinates_do_not_promote(self):
    s = n.Stream()
    s.feed(b"X"*(n.MAX_LINE+1), 2.)
    s.feed(frame(GGA), 2.1)
    self.assertIsNone(s.claim_s)
    s.feed(frame(GGA.replace("12030", "19000")), 4.)
    self.assertEqual((s.claim_s, s.counts["format"]), (4., 2))
    self.assertIsNone(s.gga)
    s.feed(frame(GGA), 13.)
    self.assertEqual((s.claim_s, s.gga, s.first), (4., 13., 13.))

  def test_noisy_input_cannot_create_unbounded_keys(self):
    s = n.Stream()
    for idx in range(99):
      s.feed(frame(f"GNX{idx:02},1"), 1.)
    self.assertEqual(s.counts, {"other": 99})
    self.assertIsNone(s.first)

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
                     (314.4, None, 2, True), (320., None, 2, True), (374.5, None, 2, True)])
    self.assertEqual((row["src1_s"], row["src2_s"], row["diag_s"]), ("309.0", "313.4", "314.4"))
    self.assertEqual((row["rmc_s"], row["gga_s"], row["lead_s"]), ("38.2", "38.4", "276.2"))
    self.assertEqual((row["gga_q"], row["gga_used"], row["state"]), ("1", "8", "complete"))
    self.assertIn("first1_s=309.0 first2_s=313.4 native_s=314.4", str(self.log.info.call_args_list))
    self.assertEqual(self.obs.invalid_count, 1)
    for secret in ("2350.1234", "12030.0000", "GNGGA", "GPRMC", "550e8400"):
      self.assertNotIn(secret, str(self.log.info.call_args_list)+hist.TABLE.read_text()+hist.report())

  def test_dec26_zero_used_then_rmc_then_late_qualified_gga(self):
    zero = frame(GGA.replace(",08,", ",00,"))
    row = self.play([(30.2, None, None, None), (86.9, None, 1, None), (88.8, None, 2, False),
                     (119.8, None, 2, True), (260.7, zero, None, None), (261.1, frame(RMC), None, None),
                     (266.2, zero, None, None), (321., frame(GGA), None, None), (321.2, None, None, None)])
    self.assertEqual((row["claim_s"], row["claim_q"], row["claim_used"], row["zero_used"]), ("260.7", "1", "0", "2"))
    self.assertEqual((row["first_byte_s"], row["fresh_s"], row["gga_s"], row["gga_used"]), ("260.7", "260.7", "321.0", "8"))
    self.assertEqual((row["nmea_s"], row["diag_s"], row["lead_s"]), ("261.1", "119.8", "-141.3"))
    self.assertEqual((row["GGA"], row["RMC"], row["reads"], row["state"]), ("3", "1", "4", "complete"))
    self.assertEqual(int(row["rx_bytes"]), len(zero)*2+len(frame(RMC))+len(frame(GGA)))
    self.assertIn("GGA 自報 260.7s（品質/採用 1/0）｜完整通過 321.0s", hist.report())
    self.assertIn("state=complete receiver=321.2s", str(self.log.info.call_args_list))

  def test_native_first_does_not_stop_nmea(self):
    row = self.play([(1., None, 2, True), (35., None, None, None),
                     (72., frame(GGA), None, None), (78., None, None, None), (132., None, None, None)])
    self.assertEqual(row["lead_s"], "-71.0")
    self.assertEqual(row["src1_s"], "?")
    self.assertEqual(row["rmc_s"], "?")
    self.assertIn("no_bytes", str(self.log.info.call_args_list))

  def test_high_rate_input_checkpoints_are_bounded(self):
    chunk = frame("GPGSV,1,1,00") + frame("GNVTG,0,T,,,,,0,K")
    samples = [(i/20, chunk, None, None) for i in range(1, 2401)]
    with patch.object(os, "fsync") as sync:
      row = self.play([*samples, (n.LIMIT, None, None, None)])
    self.assertEqual(row["GSV"], "2400")
    self.assertEqual(row["VTG"], "2400")
    self.assertEqual(row["read_hz"], "20.0")
    self.assertEqual(row["poll_hz"], "20.0")
    self.assertEqual(int(row["rx_bytes"]), len(chunk)*2400)
    self.assertEqual(row["backlog"], "0")
    self.assertLessEqual(sync.call_count, 6)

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
    self.assertEqual(hist.read_rows()[0]["rx_bytes"], "?")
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
               (31., None, 2, True), (37., None, None, None), (91.1, None, None, None)])
    hist.History(501.).save(NS(first_source1=None, first_source2=None, first_valid_s=None),
                            n.Stream(), None, "no_port")
    with patch.dict(sys.modules, {"openpilot.system.qcomgpsd.fix_history": hist}), patch.object(sys, "argv", ["compare_fixes", "--boots"]), \
         patch("sys.stdout", new_callable=io.StringIO) as stdout:
      compare_fixes.main()
    output = stdout.getvalue()
    self.assertIn("首 72.7 10.0 10.0 30.0 31.0 21.0 1/8 complete", output)
    self.assertIn("續 501.0 ? ? ? ? ? ?/? no_port", output)
    self.assertNotIn("最快", output)

  def test_table_joins_startup_ack_and_passive_first_tracking_once(self):
    self.obs.acquisition.milestones["track_s"] = 36.2
    take = Mock(return_value=("rtc_hint", "OK", "reloaded", "paired_1980"))
    with patch.dict(sys.modules, {"openpilot.system.qcomgpsd.xtra": NS(take_startup_summary=take)}):
      self.play([(42.1, None, 1, None), (43.5, None, 2, True), (44.5, frame(GGA), None, None),
                 (104.6, None, None, None)])
    take.assert_called_once_with()
    self.assertIn("complete rtc_hint/OK reloaded 36.2", hist.report())
    self.assertIn("最新 XTRA 原因：paired_1980", hist.report())
    self.assertEqual(hist.read_rows()[0]["diag_s"], "43.5")

  def test_v5_history_and_route35_do_not_backfill_or_count_raw_errors(self):
    old = dict.fromkeys(hist.V5, "?") | {"gps_err": "568", "diag_s": "78.7"}
    hist.TABLE.write_text("\t".join(hist.V5)+"\n"+"\t".join(old.values())+"\n")
    self.obs.orbit_snapshot = {"used_fix": "0/4/0", "gps_err": "22530", "glo_err": "15"}
    self.obs.evidence_snapshot = {
      "gps_xtra_sv": "0", "gps_poly_sv": "0", "glo_xtra_sv": "16", "glo_poly_sv": "16", "glo_poly_s": "0.21",
      "glo_used_s": "95.60", "gps_up": "238", "gps_down": "68", "gps_p256": "39", "gps_m256": "0",
      "parity_good": "189", "parity_total": "425",
    }
    details = {"timeout_at": "upload_connect", "timeout_ms": "604", "outport_ack": "CME_405", "start_ack": "OK"}
    summary = ("verified", "unavailable", "failed", "TimeoutError", details)
    stream = n.Stream()
    stream.listen_s = self.obs.first_valid_s = 95.6
    hist.History(20., summary).save(self.obs, stream, .1, "no_bytes")
    previous, new = hist.read_rows()
    self.assertEqual(previous["gps_err"], "568")
    self.assertTrue(all(previous[k] == "?" for k in (*hist.LINK, *hist.EVIDENCE, "nmea_30")))
    self.assertEqual((new["nmea_30"], new["xtra_age_h"]), ("zero_bytes", "?"))
    text = hist.report()
    for s in ("GPS 0/0 ? ?", "GLONASS 16/16 0.21 95.60", "189/425（44.5%）", "238/68", "39/0", "22530/15",
              "XTRA 逾時 1/1", "upload_connect", "604", "CME_405", "非錯誤次數"):
      self.assertIn(s, text)
    self.assertNotIn("校驗錯增量", text)

  def test_nmea_early_window_excludes_unopened_short_or_buffered_traffic(self):
    summary = ("verified", "OK", "current", "receiver_valid", "3.5", {"outport_ack": "OK"})
    for opened, age, buffered, fresh, expected in [(None, 30, False, None, "?"), (3, 29, False, None, "?"),
                                                    (3, 30, True, None, "buffered_only"), (3, 35, False, 34, "zero_bytes"),
                                                    (3, 30, False, 33, "fresh")]:
      s = n.Stream()
      s.listen_s = age
      if buffered:
        s.received(10, 2, buffered=True)
      if fresh is not None:
        s.received(20, fresh)
      h = hist.History(20., summary)
      h.save(self.obs, s, opened, "listening")
      self.assertEqual((h.last["nmea_30"], h.last["xtra_age_h"]), (expected, "3.5"))
    rows = [h.last | {"run": "1", "nmea_30": k} for k in ("zero_bytes", "buffered_only", "fresh", "?")]
    rows += [h.last | {"run": "2"}, h.last | {"run": "1", "boot": "?"}]
    self.assertIn("輔助成功 2/3", hist.link_report(rows)[-1])
    self.assertEqual(hist.link_report([h.last | {"run": "1", "nmea_30": "?", "outport_ack": "?"}]), [])

  def test_late_native_adoption_persists_after_reader_closes(self):
    self.obs.first_valid_s = 95.6
    self.obs.orbit_snapshot = {"used_fix": "0/4/0"}
    self.obs.evidence_snapshot = {"glo_used_s": "95.60"}
    rd, wr = os.pipe()
    os.set_blocking(rd, False)
    self.addCleanup(os.close, wr)
    os.write(wr, frame(GGA))
    self.clock.return_value = self.obs.start + 95.6
    def advance(delay):
      if delay == 1.:
        with self.assertRaises(OSError):
          os.fstat(rd)
        if "gps_poly_s" not in self.obs.evidence_snapshot:
          self.obs.evidence_snapshot = self.obs.evidence_snapshot | {"gps_poly_s": "157.10"}
        else:
          self.assertEqual(hist.read_rows()[-1]["gps_poly_s"], "157.10")
          self.obs.evidence_snapshot = self.obs.evidence_snapshot | {"gps_used_s": "158.00"}
      self.clock.return_value += 60.5 if delay < 1 else 1.
    with patch.object(n, "connect", return_value=(rd, "listening")) as connect, patch.object(n.time, "sleep", side_effect=advance):
      n.monitor(self.obs)
    connect.assert_called_once()
    row, = hist.read_rows()
    self.assertEqual((row["state"], row["used_fix"], row["glo_used_s"], row["gps_used_s"]), ("complete", "0/4/0", "95.60", "158.00"))

  def test_latest_reset_remains_visible_after_verified_restart(self):
    first = dict.fromkeys(hist.FIELDS, "?") | {"boot": "B2a57", "run": "1", "time_source": "none", "time_ack": "no_time",
                                               "xtra": "skipped", "xtra_reason": "reset_no_cell_time", "nmea_30": "fresh"}
    again = first | {"run": "2", "time_source": "verified", "time_ack": "OK", "xtra": "current", "xtra_reason": "receiver_valid"}
    with patch.object(hist, "read_rows", return_value=[first, again]):
      out = hist.report()
    self.assertIn("2a57 第1次 none/no_time skipped（無可用基地台時間）", out)
    self.assertIn("最新 XTRA 原因：receiver_valid", out)
    success = first | {"time_source": "cell_hint", "time_ack": "OK", "xtra": "cell_reloaded", "xtra_reason": "cell_empty_24h"}
    self.assertIn("輔助成功 0/1", hist.link_report([success])[-1])
    self.assertIn("基地台時間查詢逾時", hist.reset_report([first | {"timeout_at": "qlts_1"}])[0])
    self.assertEqual(hist.reset_report([again]), [])

  def test_startup_comparison_separates_old_rtc_reload_from_time_only(self):
    base = dict.fromkeys(hist.FIELDS, "?") | {"run": "1", "time_source": "rtc_hint", "time_ack": "OK", "xtra": "reloaded"}
    hint = base | {"xtra": "time_only"}
    rows = [
      base | {"boot": "B7bd4", "track_s": "2.3", "state": "no_position_sentence"},
      base | {"boot": "B1060", "track_s": "2.3", "src2_s": "789.8", "diag_s": "815.8"},
      base | {"boot": "B1060", "run": "2", "diag_s": "0.6"},
      hint | {"boot": "B1234", "src2_s": "5.0", "diag_s": "7.0"},
      hint | {"boot": "B5678", "track_s": "0.0", "src2_s": "7.0", "diag_s": "11.0"},
      hint | {"boot": "B9012", "time_ack": "rejected", "xtra": "failed", "diag_s": "nan"},
    ]
    with patch.object(hist, "read_rows", return_value=rows):
      out = hist.report()
    self.assertIn("rtc_hint/OK reloaded 1/2 1 2.3 789.8 815.8", out)
    self.assertIn("rtc_hint/OK time_only 2/2 0 0.0 6.0 9.0", out)
    self.assertIn("rtc_hint/rejected failed 0/1 1 ? ? ?", out)
    self.assertEqual(hist.startup_groups([base, base | {"boot": "B1234", "xtra": "?"}]), [])

  def test_previous_metrics_survive_new_columns_and_unknown_times(self):
    hist.History(90.).save(self.obs, n.Stream(), 0., "listening")
    row = hist.read_rows()[0]
    hist.TABLE.write_text("\t".join(hist.V2)+"\n"+"\t".join(row[k] for k in hist.V2)+"\n")
    hist.History(91., ("verified", "OK", "pending", "readback_unconfirmed")).save(
      self.obs, n.Stream(), None, "no_port")
    old, new = hist.read_rows()
    self.assertTrue(all(old[k] == row[k] for k in hist.V2))
    self.assertTrue(all(old[k] == "?" for k in (*hist.ASSIST, "track_s")))
    self.assertEqual(new["track_s"], "?")
    self.assertIn("no_port verified/OK pending ?", hist.report())

  def test_v3_upgrade_and_passive_orbit_summary(self):
    hist.History(90., ("verified", "OK", "current", "receiver_valid")).save(self.obs, n.Stream(), None, "no_port")
    row = hist.read_rows()[0]
    hist.TABLE.write_text("\t".join(hist.V3)+"\n"+"\t".join(row[k] for k in hist.V3)+"\n")
    self.assertNotIn("軌道觀察", hist.report())
    snapshot = {"poly1_s": "241.20", "poly4_s": "576.79", "poly_sv": "4", "xtra_sv": "3", "poly_reports": "7",
                "used_fix": "2/2/0", "gps_err": "12", "glo_err": "4", "fresh_peak": "6"}
    obs = NS(first_valid_s=576.9, first_source1=343.1, first_source2=361.9, orbit_snapshot=snapshot,
             acquisition=NS(milestones={"track_s": 3.2}))
    hist.History(103.9, ("verified", "recent", "current", "receiver_valid", "109.7")).save(obs, n.Stream(), None, "no_port")
    old, new = hist.read_rows()
    self.assertTrue(all(old[k] == row[k] for k in hist.V3))
    self.assertTrue(all(old[k] == "?" for k in (*hist.ORBIT, "xtra_age_h")))
    self.assertEqual({k: new[k] for k in hist.ORBIT}, snapshot)
    report = hist.report()
    self.assertIn("verified/recent current 3.2", report)
    self.assertIn("2 109.7 241.20 576.79 7 3/4 2/2/0 6 12/4 追蹤至來源2:358.7", report)
    self.assertIn("XTRA 來源不代表用於解算", report)

  def test_v4_upgrade_keeps_orbit_and_separates_dr_from_native_tracking(self):
    hist.History(20., ("verified", "recent", "current", "receiver_valid", "25.5")).save(self.obs, n.Stream(), None, "no_port")
    row, = hist.read_rows()
    hist.TABLE.write_text("\t".join(hist.V4)+"\n"+"\t".join(row[k] for k in hist.V4)+"\n")
    self.assertNotIn("DR 星系", hist.report())
    self.obs.acquisition.milestones["track_s"] = 68.6
    self.obs.first_valid_s = 78.7
    self.obs.signal_snapshot = {
      "gps_search_s": "1.30", "gps_verify_s": "68.20", "gps_track_s": "68.60", "glo_search_s": "1.10",
      "dr_gps_signal_s": "68.19", "dr_gps_track_s": "68.31", "dr_gps_usable_s": "68.50",
      "dr_gps_rows": "71", "dr_gps_fresh": "69", "dr_gps_usable": "60",
      "dr_sbas_signal_s": "12.84", "dr_sbas_verify_s": "12.84", "dr_sbas_rows": "248", "dr_sbas_fresh": "6", "dr_sbas_usable": "0",
      "reset_first": "8", "reset_last": "0", "reset_breaks": "1",
    }
    hist.History(18.1).save(self.obs, n.Stream(), None, "no_bytes")
    old, new = hist.read_rows()
    self.assertTrue(all(old[k] == row[k] for k in hist.V4))
    self.assertTrue(all(old[k] == "?" for k in hist.SIGNALS))
    self.assertEqual({k: new[k] for k in hist.SIGNALS if new[k] != "?"}, self.obs.signal_snapshot)
    self.assertEqual(new["track_s"], "68.6")
    report = hist.report()
    self.assertIn("GPS 1.30/68.20/68.60｜GLONASS 1.10/?/?", report)
    self.assertIn("GPS 68.19 ?/?/68.31 68.50 71/69/60", report)
    self.assertIn("SBAS 12.84 ?/12.84/? ? 248/6/0", report)
    self.assertIn("北斗 ? ?/?/? ? ?/?/?", report)
    self.assertIn("8 → 0｜增量 ?｜計數倒退 1 次", report)

  def test_dr_and_regular_snapshots_survive_first_fix_and_later_reports(self):
    states = [NS(svId=i, observationState=NS(raw=i), carrierNoise=3000, measurementStatus=NS(
      freshMeasurementIndicator=True, measurementNotUsable=False, tentativeMeasurement=False,
      satelliteTimeIsKnown=True, multipathIndicator=False, imdJammingIndicator=False, lteB13TxJammingIndicator=False))
      for i in (1, 2, 5)]
    rx = NS(gpsWeek=0, gpsMilliseconds=0, gpsClockTimeUncertaintyMs=0, gpsLeapSeconds=0, gpsClockSource=0,
            clockResets=7, sv=states)
    for source in ("gps", "glonass"):
      self.obs.measurement(NS(source=source, sv=states))
    for source in (0, 1, 2, 6):
      rx.source = NS(raw=source)
      self.obs.receiver_clock(rx)
    self.obs.position(NS(hasFix=True, verticalAccuracy=1.56))
    rx.clockResets = 8
    self.obs.receiver_clock(rx)
    hist.History(18.1).save(self.obs, n.Stream(), None, "no_port")
    row, = hist.read_rows()
    self.assertTrue(all(row[k] != "?" for k in hist.SIGNALS))
    self.assertEqual((row["dr_sbas_rows"], row["dr_sbas_fresh"], row["dr_sbas_usable"], row["reset_last"]), ("3", "3", "1", "7"))

  def test_populated_signal_history_stays_bounded_and_skips_duplicate_writes(self):
    self.obs.signal_snapshot = {k: "899.99" if k.endswith("_s") else "100000" for k in hist.SIGNALS}
    self.obs.signal_snapshot.update(reset_first="4294967294", reset_last="4294967294", reset_delta="0", reset_breaks="0")
    with patch.object(os, "fsync") as sync:
      for i in range(41):
        history = hist.History(18.+i)
        for _ in range(2):
          history.save(self.obs, n.Stream(), 0., "listening")
      self.assertEqual(sync.call_count, 41)
    rows = hist.read_rows()
    self.assertEqual((len(rows), rows[0]["run"], rows[-1]["run"]), (40, "2", "41"))
    self.assertLessEqual(hist.TABLE.stat().st_size, hist.MAX_BYTES)
    self.assertEqual(hist.report().count("DR 星系"), 1)
    self.assertIn("4294967294 → 4294967294｜增量 0｜計數倒退 0 次", hist.report())

  def test_unknown_and_malformed_orbit_data(self):
    obs = NS(first_valid_s=None, first_source1=None, first_source2=None, orbit_snapshot={"poly_reports": "0"})
    history = hist.History(17.)
    history.save(obs, n.Stream(), None, "listening")
    row, = hist.read_rows()
    self.assertEqual((row["poly_reports"], row["poly_sv"], row["xtra_sv"]), ("0", "?", "?"))
    self.assertEqual(hist.wait_stage(row), "未見來源2")
    self.assertEqual(hist.wait_stage(row | {"src2_s": "1.0"}), "已見來源2未定位")
    self.assertEqual(hist.wait_stage(row | {"src2_s": "1.0", "diag_s": "6.0"}), "來源2至定位:5.0")
    obs.orbit_snapshot = {"used_fix": "../x/0"}
    with self.assertRaises(ValueError):
      history.save(obs, n.Stream(), None, "complete")
    self.assertEqual(hist.read_rows(), [row])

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

  def test_existing_v1_table_retains_hits_and_marks_missing_metrics(self):
    key = hist.boot_tag()
    data = [key, "1", "43.7", "0.2", "261.1", "?", "261.1", "?", "?", "86.9", "88.8", "119.8", "-141.3", "complete"]
    hist.TABLE.write_text("\t".join(hist.LEGACY)+"\n"+"\t".join(data)+"\n")
    original = hist.TABLE.read_bytes()
    self.assertIn("119.8 -141.3 ?/? complete", hist.report())
    self.assertEqual(hist.TABLE.read_bytes(), original)
    record = hist.History(621.)
    stream = n.Stream()
    stream.feed(frame(NO_FIX), .8)
    record.save(self.obs, stream, 0., "searching")
    old, new = hist.read_rows()
    self.assertEqual([old[k] for k in hist.LEGACY], data)
    self.assertTrue(all(old[field] == "?" for field in hist.METRICS))
    self.assertEqual((new["run"], new["first_byte_s"], new["GGA"], new["checksum"]), ("2", "0.8", "1", "0"))
    self.assertEqual(hist.TABLE.stat().st_mode & 0o777, 0o600)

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

  def test_bounded_drain_and_residual_queue(self):
    s = n.Stream()
    chunk = frame("GPGSV,1,1,00")
    with patch.object(n.select, "select", return_value=([7], [], [])), \
         patch.object(n.fcntl, "ioctl", return_value=n.struct.pack("=i", 5632)), \
         patch.object(n, "read_available", return_value=chunk) as read:
      self.assertTrue(n.drain(7, s, 0.))
      self.assertEqual(read.call_count, n.READ_BUDGET)
      self.assertEqual((s.polls, s.reads, s.peak_queue, s.backlog), (1, n.READ_BUDGET, 5632, 1))
      self.assertEqual(s.total, len(chunk)*n.READ_BUDGET)

  def test_missing_queue_ioctl_keeps_real_reader_functional(self):
    rd, wr = os.pipe()
    self.addCleanup(os.close, rd)
    self.addCleanup(os.close, wr)
    os.set_blocking(rd, False)
    s = n.Stream()
    os.write(wr, frame(GGA))
    with patch.object(n.fcntl, "ioctl", side_effect=OSError(errno.ENOTTY, "unavailable")):
      self.assertFalse(n.drain(rd, s, 0.))
      self.assertFalse(n.drain(rd, s, 0.))
    self.assertEqual((s.polls, s.reads, s.peak_queue, s.backlog), (2, 1, None, 0))
    self.assertEqual(s.used, 8)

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
      startup = n.Stream()
      fd, state = n.open_reader(startup, n.time.monotonic())
      self.assertGreater(startup.discarded, 0)
      self.assertEqual(startup.total, startup.discarded)
      self.assertIsNotNone(startup.first_byte)
      self.assertIsNone(startup.first_fresh)
      self.assertFalse(startup.seen)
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
