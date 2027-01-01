"""Manual, read-only RTC diagnostics from short-monotonic kernel boot journals."""
import os
import re
import stat
from heapq import nlargest
from itertools import islice
from pathlib import Path

import capnp
import zstandard as zstd

from openpilot.cereal import log
from openpilot.system.qcomgpsd.xtra import is_offroad

BOOT = Path("/data/media/0/realdata/boot")
LIMIT = 8 * 1024 * 1024
RTC = re.compile(rb"setting system clock to [0-9 :-]{1,24} UTC \(([0-9]{1,10})\)")
POWER = re.compile(rb"PMIC@SID0:? (Unknown )?[Pp]ower-(on|off) reason(?:: (?:Triggered from )?" +
                   rb"(CBL|PS_HOLD|Hard Reset|PON1|KPDPWR|KPDPWR_N|RESIN|RESIN_N|RTC|SMPL|USB_CHG|DC_CHG|PMIC_WD|UVLO|OTST3|GP1|GP2)\b)?")


def parse(journal):
  stamp = RTC.search(journal)
  reasons = {}
  for match in POWER.finditer(journal):
    unknown, side, reason = match.groups(b"")
    reasons[side] = "未知" if unknown else reason.decode("ascii") or "其他"
    if len(reasons) == 2:
      break
  return int(stamp[1]) if stamp else None, reasons.get(b"on", "?"), reasons.get(b"off", "?")


def read_boot(path):
  with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
      raise ValueError
    with zstd.ZstdDecompressor(max_window_size=LIMIT).stream_reader(f) as stream:
      data = stream.read(LIMIT + 1)
  if len(data) > LIMIT:
    raise ValueError
  # bootlog.cc writes initData followed by one boot message.
  for event in islice(log.Event.read_multiple_bytes(data), 2):
    if event.which() == "boot":
      for cmd in event.boot.commands.entries:
        if "journalctl" in cmd.key:
          return parse(cmd.value)
  raise ValueError


def report():
  if not is_offroad():
    return "僅限待機時讀取開機紀錄。"
  try:
    # BootCount is chronological even when RTC/file timestamps are wrong.
    paths = nlargest(12, (p for p in BOOT.iterdir() if re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]{10}\.zst", p.name)))
  except OSError:
    paths = []
  if not paths:
    return "沒有可讀取的開機紀錄。"
  lines = ["開機序號 RTC起始秒 與上次相比 SID0開機/關機原因（?＝資料不足）"]
  last_id = last_tick = None
  for path in reversed(paths):
    if not is_offroad():
      lines.append("已離開待機，停止讀取。")
      break
    number = int(path.name[:8], 16)
    try:
      tick, on, off = read_boot(path)
    except (OSError, ValueError, capnp.KjException, zstd.ZstdError):
      tick, on, off = None, "?", "?"
    change = "?"
    if last_id == number - 1 and last_tick is not None and tick is not None:
      change = f"倒退{last_tick-tick}秒" if tick < last_tick else f"+{tick-last_tick}秒"
    lines.append(f"{number:08x} {tick if tick is not None else '?'} {change} {on}/{off}")
    last_id, last_tick = number, tick
  lines.append("RTC 倒退不代表已查明斷電原因。")
  return "\n".join(lines)


if __name__ == "__main__":
  print(report())
