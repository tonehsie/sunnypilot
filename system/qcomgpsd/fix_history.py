"""Bounded per-receiver diagnostics, independent of wall-clock synchronization and swaglog rotation."""
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

TABLE = Path("/data/sunnypilot-gnss/first-fixes.tsv")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
MAX_ROWS = 40
FIELDS = "boot run start_s open_s nmea_s gga_s rmc_s gga_q gga_used src1_s src2_s diag_s lead_s state".split()


def boot_tag():
  try:
    value = BOOT_ID.read_text().strip().lower()
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
      return "B" + hashlib.sha256(value.encode()).hexdigest()[:12]
  except (OSError, ValueError):
    pass
  return "?"


def read_rows():
  try:
    fd = os.open(TABLE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  except FileNotFoundError:
    return []
  with os.fdopen(fd, "r", encoding="ascii") as src:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 32768:
      raise ValueError("untrusted table")
    header, *lines = src.read().splitlines() or [""]
  if header.split("\t") != FIELDS:
    raise ValueError("unexpected table version")
  rows = []
  for line in lines[-MAX_ROWS:]:
    values = line.split("\t")
    if len(values) != len(FIELDS) or not all(re.fullmatch(r"[a-zA-Z0-9_?.-]{1,32}", v) for v in values):
      raise ValueError("malformed table")
    rows.append(dict(zip(FIELDS, values, strict=True)))
  return rows


def seconds(value):
  return "?" if value is None else f"{value:.1f}"


class History:
  """One writer per qcomgpsd lifetime. Save each milestone, not every sentence."""
  def __init__(self, start):
    self.rows = read_rows()
    self.boot = boot_tag()
    runs = [int(r["run"]) for r in self.rows if r["boot"] == self.boot and r["run"].isdigit()]
    self.run = str(max(runs, default=0)+1) if self.boot != "?" else "?"
    self.start = seconds(start)
    self.rows = self.rows[-(MAX_ROWS-1):]
    self.last = None

  def save(self, obs, stream, opened, state):
    # A positive lead means a valid NMEA message arrived before the native fix.
    native = obs.first_valid_s
    first = stream.first
    lead = native-first if native is not None and first is not None else None
    values = [self.boot, self.run, self.start, seconds(opened), seconds(first), seconds(stream.gga), seconds(stream.rmc),
              str(stream.quality) if stream.quality is not None else "?", str(stream.used) if stream.used is not None else "?",
              seconds(obs.first_source1), seconds(obs.first_source2), seconds(native), seconds(lead), state]
    record = dict(zip(FIELDS, values, strict=True))
    if self.last == record:
      return
    lines = ["\t".join(FIELDS), *("\t".join(row[k] for k in FIELDS) for row in self.rows), "\t".join(values)]
    TABLE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=TABLE.parent, delete=False) as tmp:
      try:
        tmp.write("\n".join(lines) + "\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        os.replace(tmp.name, TABLE)
      finally:
        Path(tmp.name).unlink(missing_ok=True)
    self.last = record


def report():
  try:
    rows = read_rows()
  except (OSError, ValueError):
    return "無法讀取 EG25 開機比較表。"
  if not rows:
    return "尚無新版 EG25 開機紀錄。"
  out = ["EG25 最近 10 趟（秒）｜首＝本次開機首次記錄，續＝同次開機再啟動，?＝未觀察到",
         "順序 開機 啟動 NMEA 來源1 來源2 原生 領先 GGA品質/採用 狀態"]
  for i, row in enumerate(rows[-10:], max(1, len(rows)-9)):
    kind = {"?": "?", "1": "首"}.get(row["run"], "續")
    name = row["boot"][-4:] + kind
    values = [row[k] for k in ("start_s", "nmea_s", "src1_s", "src2_s", "diag_s", "lead_s")]
    out.append(" ".join([str(i), name, *values, row["gga_q"]+"/"+row["gga_used"], row["state"]]))
  out.append("啟動＝開機至監測開始；其餘從監測開始算。領先＝原生－NMEA，正數代表 NMEA 較早。")
  return "\n".join(out)
