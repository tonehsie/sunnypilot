import io
import json
import sys
import unittest
from unittest.mock import patch

from openpilot.system.qcomgpsd import compare_fixes as cli, fix_history


def entry(msg, key="msg$s"):
  return json.dumps({key: "EG25 XTRA: " + msg})


class TestStartReport(unittest.TestCase):
  def test_first_runs_only_keep_missing_fixes(self):
    row = {"boot": "B00000000cafe", "run": "1", "start_s": "23.4", "diag_s": "389.3", "time_source": "rtc_hint", "time_ack": "OK", "xtra": "time_only"}
    rows = [row, dict(row, run="2", diag_s="1.2"), dict(row, boot="B00000000babe", diag_s="?"), dict(row, boot="?", diag_s="1.3")]
    with patch.object(fix_history, "read_rows", return_value=rows):
      text = cli.timing([])
    self.assertIn("cafe rtc_hint/OK time_only 23.4 389.3 412.7", text)
    self.assertIn("babe rtc_hint/OK time_only 23.4 ? ?", text)
    self.assertEqual(text.count("rtc_hint/OK"), 2)
    self.assertIn("尚無計時日誌", text)

  def test_cli_reads_only_numeric_timings(self):
    lines = ["{EG25 XTRA: ", entry("prestart summary source=verified"), entry("deferred confirmed step=3 remaining_s=123"),
             entry("prestart summary source=none prestart_ms=219 wait_ms=0 time_ack_ms=? load_ack_ms=32 readback_ms=20"),
             entry("deferred retry step=1 reason=private age_ms=2034", "msg"), entry("deferred confirmed step=2 remaining_s=123 age_ms=7156"),
             entry("prestart summary prestart_ms=17 wait_ms=private upload_ms=11 readback_ms=?")]
    with patch.object(fix_history, "read_rows", side_effect=ValueError), patch.object(sys, "argv", ["compare_fixes", "--timing"]), \
         patch.object(cli, "swaglog", return_value=iter(lines)), patch("sys.stdout", new_callable=io.StringIO) as stdout:
      cli.main()
    text = stdout.getvalue()
    self.assertIn("無法讀取開機紀錄", text)
    self.assertIn("219 0 ? ? 32 20\n17 ? ? 11 ? ?", text)
    self.assertIn("待重試 1 2034\n確認 2 7156", text)
    self.assertNotIn("確認 3", text)
    self.assertNotIn("private", text)

  def test_recent_timings_only(self):
    with patch.object(fix_history, "read_rows", return_value=[]):
      text = cli.timing(entry(f"prestart summary prestart_ms={i}") for i in range(100, 111))
    self.assertNotIn("100 ? ? ? ?", text)
    self.assertIn("110 ? ? ? ?", text)

  def test_only_last_known_history_status_without_identifying_data(self):
    lines = [json.dumps({"msg": "EG25 PQ: history " + tail}) for tail in ("not_qualified", "checked correction_ms=7890", "private")]
    with patch.object(fix_history, "read_rows", return_value=[]):
      report = cli.timing(lines)
    self.assertIn("最近一次歷史補學習：已跨日核對", report)
    self.assertNotIn("private", report)
    self.assertNotIn("7890", report)

  def test_clock_diagnostic_only_from_first_fix(self):
    fields = "rx_first_s=1.23 rx_run_s=2.35 rx_fix_delta_ms=-65 rx_independent=?"
    with patch.object(fix_history, "read_rows", return_value=[]):
      report = cli.timing([json.dumps({"msg": "EG25 health: " + label + fields}) for label in ("boot=10 ", "first fix ")])
    self.assertEqual(report.count("1.23 2.35 -65"), 1)
    self.assertIn("1.23 2.35 -65 ? ? ? ?", report)

  def test_early_clock_diagnostic_keeps_whole_week_disagreement(self):
    fields = ("rx_first_s=1.23 rx_run_s=2.35 rx_fix_delta_ms=0 rx_independent=? " +
              "rx_early_s=3.50 rx_early_src=6 rx_early_leap=18 rx_early_delta_ms=-619315200000")
    with patch.object(fix_history, "read_rows", return_value=[]):
      report = cli.timing([json.dumps({"msg$s": "EG25 health: first fix " + fields})])
    self.assertIn("1.23 2.35 0 3.50 6 18 -619315200000", report)
