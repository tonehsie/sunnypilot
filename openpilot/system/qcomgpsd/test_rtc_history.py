import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zstandard as zstd

from openpilot.cereal import log
from openpilot.system.qcomgpsd import rtc_history as h


class TestRTCHistory(unittest.TestCase):
  def setUp(self):
    root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.enterContext(patch.object(h, "BOOT", root))
    self.parked = self.enterContext(patch.object(h, "is_offroad", return_value=True))

  def write(self, number, tick, reason=b"Power-off reason: Triggered from PS_HOLD"):
    data = log.Event.new_message()
    entry = data.init("boot").commands.init("entries", 1)[0]
    entry.key = "journalctl -b -n 2000 -o short-monotonic --no-pager"
    entry.value = (f"setting system clock to 1970-01-01 00:00:06 UTC ({tick})\n".encode() +
                   b"PMIC@SID0 Power-on reason: Triggered from CBL\nPMIC@SID0: " + reason +
                   b"\nPMIC@SID2: Power-off reason: Triggered from GP1\nprivate content")
    path = h.BOOT / f"{number:08x}--1234abcdef.zst"
    path.write_bytes(zstd.ZstdCompressor().compress(log.Event.new_message().to_bytes() + data.to_bytes()))
    return path

  def test_real_boot_format_rollback_and_privacy(self):
    self.write(0x7e, 6, b"Unknown power-off reason")
    self.write(0x7d, 2314939)
    self.write(0x7f, 170)
    result = h.report()
    self.assertIn("0000007d 2314939 ? CBL/PS_HOLD", result)
    self.assertIn("0000007e 6 倒退2314933秒 CBL/未知", result)
    self.assertIn("0000007f 170 +164秒 CBL/PS_HOLD", result)
    for private in ("private", "GP1", "1234abcdef"):
      self.assertNotIn(private, result)

  def test_missing_or_corrupt_does_not_bridge_gaps(self):
    self.assertIn("沒有可讀取", h.report())
    target = self.write(1, 300)
    self.write(2, 10).write_bytes(b"broken")
    self.write(3, 4)
    (h.BOOT / "00000004--1234abcdef.zst").symlink_to(target)
    self.write(6, 0)
    result = h.report()
    self.assertIn("00000002 ? ? ?/?", result)
    self.assertIn("00000003 4 ? CBL/PS_HOLD", result)
    self.assertIn("00000004 ? ? ?/?", result)
    self.assertIn("00000006 0 ? CBL/PS_HOLD", result)
    self.assertEqual(h.parse(b"PMIC@SID0: Power-off reason: Triggered from PRIVATE"), (None, "?", "其他"))

  def test_offroad_and_resource_limits(self):
    for i in range(13):
      self.write(i, i)
    with patch.object(h, "read_boot", wraps=h.read_boot) as read:
      self.parked.return_value = False
      self.assertIn("僅限待機", h.report())
      read.assert_not_called()
      self.parked.return_value = True
      self.assertNotIn("00000000", h.report())
      self.assertEqual(read.call_count, 12)
      self.parked.side_effect = [True, True, False]
      self.assertIn("停止讀取", h.report())
      self.assertEqual(read.call_count, 13)
    large = self.write(14, 14)
    large.write_bytes(zstd.ZstdCompressor().compress(bytes(2000)))
    with patch.object(h, "LIMIT", 1024), self.assertRaises((ValueError, zstd.ZstdError)):
      h.read_boot(large)
