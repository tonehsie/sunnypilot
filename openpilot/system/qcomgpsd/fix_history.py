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
LEGACY = "boot run start_s open_s nmea_s gga_s rmc_s gga_q gga_used src1_s src2_s diag_s lead_s state".split()
KINDS = ("GGA", "RMC", "GSA", "GSV", "VTG", "GLL", "ZDA")
COUNTS = (*KINDS, "other", "checksum", "blank_time", "format", "zero_used")
METRICS = ("first_byte_s", "fresh_s", "rx_bytes", "buffered_bytes", "claim_s", "claim_q", "claim_used",
           *COUNTS, "polls", "reads", "poll_hz", "read_hz", "peak_queue", "backlog")
V2 = [*LEGACY, *METRICS]
ASSIST = ("time_source", "time_ack", "xtra", "xtra_reason")
FIELDS = [*V2, *ASSIST, "track_s"]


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
  keys = header.split("\t")
  if keys not in (LEGACY, V2, FIELDS):
    raise ValueError("unexpected table version")
  rows = []
  for line in lines[-MAX_ROWS:]:
    values = line.split("\t")
    if len(values) != len(keys) or not all(re.fullmatch(r"[a-zA-Z0-9_?.-]{1,32}", v) for v in values):
      raise ValueError("malformed table")
    # Do not backfill unavailable measurements as zeros on upgrade.
    rows.append(dict.fromkeys(FIELDS, "?") | dict(zip(keys, values, strict=True)))
  return rows


def seconds(value):
  return "?" if value is None else f"{value:.1f}"


def first_track(obs):
  return getattr(getattr(obs, "acquisition", None), "milestones", {}).get("track_s")


class History:
  """One writer per qcomgpsd lifetime. Save each milestone, not every sentence."""
  def __init__(self, start, summary=None):
    self.summary = summary or ("?",) * len(ASSIST)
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
    def rate(number):
      return seconds(number/stream.listen_s) if stream.listen_s >= 1. else "?"

    metrics = [seconds(stream.first_byte), seconds(stream.first_fresh), stream.total, stream.discarded, seconds(stream.claim_s),
               stream.claim_q, stream.claim_used, *(stream.counts[k] for k in COUNTS), stream.polls, stream.reads,
               rate(stream.polls), rate(stream.reads), stream.peak_queue, stream.backlog]
    if opened is None and stream.first_byte is None:
      # A failed open is not a successful measurement of zero traffic.
      metrics = [None] * len(METRICS)
    values.extend(str(v) if v is not None else "?" for v in metrics)
    values.extend(self.summary)
    values.append(seconds(first_track(obs)))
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


def startup_groups(rows):
  """Compare first starts only, when requested by the CLI; never rank missing fixes as fast or slow."""
  from statistics import median

  groups = {}
  for row in rows:
    key = (row["time_source"], row["time_ack"], row["xtra"])
    if row["run"] == "1" and row["boot"] != "?" and "?" not in key:
      groups.setdefault(key, []).append(row)
  if not groups:
    return []

  out = [f"啟動方式比較（最近 {len(rows)} 筆中可分組的首趟，僅計已觀察到的秒數）",
         "時源/注時 XTRA 原生定位/趟數 未見原生 首追蹤中位 來源2中位 原生中位"]
  for (source, ack, xtra), group in groups.items():
    times = {}
    for key in ("track_s", "src2_s", "diag_s"):
      times[key] = [float(r[key]) for r in group if re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]+)?", r[key])]
    fixed = len(times["diag_s"])
    medians = [seconds(median(t)) if t else "?" for t in times.values()]
    out.append(" ".join([f"{source}/{ack}", xtra, f"{fixed}/{len(group)}", str(len(group)-fixed), *medians]))
  out.append("未見原生含觀察中或紀錄提前結束，不能當成定位失敗；分組差異不代表因果。")
  return out


def report():
  try:
    rows = read_rows()
  except (OSError, ValueError):
    return "無法讀取 EG25 開機比較表。"
  if not rows:
    return "尚無新版 EG25 開機紀錄。"
  out = ["EG25 最近 10 趟（秒）｜首＝本次開機首次記錄，續＝同次開機再啟動，?＝未觀察到",
         "順序 開機 啟動 NMEA 來源1 來源2 原生 領先 GGA品質/採用 狀態 時源/注時 XTRA 首追蹤"]
  for i, row in enumerate(rows[-10:], max(1, len(rows)-9)):
    kind = {"?": "?", "1": "首"}.get(row["run"], "續")
    name = row["boot"][-4:] + kind
    values = [row[k] for k in ("start_s", "nmea_s", "src1_s", "src2_s", "diag_s", "lead_s")]
    out.append(" ".join([str(i), name, *values, row["gga_q"]+"/"+row["gga_used"], row["state"],
                         row["time_source"]+"/"+row["time_ack"], row["xtra"], row["track_s"]]))
  out.append("啟動＝開機至監測開始；其餘從監測開始算。領先＝原生－NMEA，正數代表 NMEA 較早。")
  newest = rows[-1]
  out.append("啟動前：rtc_hint＝RTC 估時，OK＝注時獲回覆；time_only＝僅注時，current＝已有有效期，reloaded＝重載已核對，pending＝待確認。")
  if newest["xtra_reason"] != "?":
    out.append(f"最新 XTRA 原因：{newest['xtra_reason']}")
  if newest["rx_bytes"] != "?":
    out.extend([
      f"最新：首讀 {newest['first_byte_s']}s｜新資料 {newest['fresh_s']}s｜總計 {newest['rx_bytes']} B（含開埠暫存 {newest['buffered_bytes']} B）",
      f"GGA 自報 {newest['claim_s']}s（品質/採用 {newest['claim_q']}/{newest['claim_used']}）｜完整通過 {newest['gga_s']}s｜RMC {newest['rmc_s']}s",
      "句數：" + " ".join(f"{k}={newest[k]}" for k in (*KINDS, "other")),
      f"校驗錯 {newest['checksum']}｜時間空白 {newest['blank_time']}｜格式異常 {newest['format']}｜自報但採用 0 顆 {newest['zero_used']}",
      f"輪詢 {newest['poll_hz']} Hz｜讀取 {newest['read_hz']} 次/秒｜待讀峰值 {newest['peak_queue']} B｜批次後仍有待讀 {newest['backlog']} 次",
    ])
  out.extend(startup_groups(rows))
  return "\n".join(out)
