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
MAX_BYTES = 32768
LEGACY = "boot run start_s open_s nmea_s gga_s rmc_s gga_q gga_used src1_s src2_s diag_s lead_s state".split()
KINDS = ("GGA", "RMC", "GSA", "GSV", "VTG", "GLL", "ZDA")
COUNTS = (*KINDS, "other", "checksum", "blank_time", "format", "zero_used")
METRICS = ("first_byte_s", "fresh_s", "rx_bytes", "buffered_bytes", "claim_s", "claim_q", "claim_used",
           *COUNTS, "polls", "reads", "poll_hz", "read_hz", "peak_queue", "backlog")
V2 = [*LEGACY, *METRICS]
ASSIST = ("time_source", "time_ack", "xtra", "xtra_reason")
V3 = [*V2, *ASSIST, "track_s"]
ORBIT = ("poly1_s", "poly4_s", "poly_sv", "xtra_sv", "used_fix", "gps_err", "glo_err", "fresh_peak", "poly_reports")
V4 = [*V3, "xtra_age_h", *ORBIT]
STAGES = ("search_s", "verify_s", "track_s")
DR_COUNTS = ("rows", "fresh", "usable")
DR_FIELDS = ("signal_s", *STAGES, "usable_s", *DR_COUNTS)
DR_SOURCES = (("dr_gps", "GPS"), ("dr_glo", "GLONASS"), ("dr_bds", "北斗"), ("dr_sbas", "SBAS"))
SIGNALS = [*(f"{p}_{k}" for p in ("gps", "glo") for k in STAGES),
           *(f"{p}_{k}" for p, _ in DR_SOURCES for k in DR_FIELDS),
           "reset_first", "reset_last", "reset_delta", "reset_breaks"]
V5 = [*V4, *SIGNALS]
SYSTEMS = (("gps", "GPS"), ("glo", "GLONASS"), ("bds", "北斗"))
EVIDENCE = [*(f"{p}_{k}" for p, _ in SYSTEMS for k in ("poly_s", "poly_sv", "xtra_sv", "used_s")),
            "gps_up", "gps_down", "gps_p256", "gps_m256", "parity_good", "parity_total"]
LINK = ("timeout_at", "timeout_ms", "outport_ack", "start_ack")
FIELDS = [*V5, *EVIDENCE, *LINK, "nmea_30"]


def boot_tag():
  try:
    value = BOOT_ID.read_text().strip().lower()
    if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
      return "B" + hashlib.sha256(value.encode()).hexdigest()[:12]
  except (OSError, ValueError):
    pass
  return "?"


def valid_row(keys, values):
  if len(keys) != len(values):
    return False
  for key, value in zip(keys, values, strict=True):
    pattern = r"\?|(?:[0-9]{1,3}|\?)(?:/(?:[0-9]{1,3}|\?)){2}" if key == "used_fix" else r"[a-zA-Z0-9_?.-]{1,32}"
    if not re.fullmatch(pattern, value):
      return False
  return True


def read_rows():
  try:
    fd = os.open(TABLE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  except FileNotFoundError:
    return []
  with os.fdopen(fd, "r", encoding="ascii") as src:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > MAX_BYTES:
      raise ValueError("untrusted table")
    header, *lines = src.read().splitlines() or [""]
  keys = header.split("\t")
  if keys not in (LEGACY, V2, V3, V4, V5, FIELDS):
    raise ValueError("unexpected table version")
  rows = []
  for line in lines[-MAX_ROWS:]:
    values = line.split("\t")
    if not valid_row(keys, values):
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
    summary = summary or ("?",) * len(ASSIST)
    self.details = {}
    if isinstance(summary[-1], dict):
      self.details = summary[-1]
      summary = summary[:-1]
    self.summary = summary[:len(ASSIST)]
    self.xtra_age_h = summary[-1] if len(summary) == len(ASSIST)+1 else "?"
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
    values.append(self.xtra_age_h)
    snapshot = getattr(obs, "orbit_snapshot", {})
    values.extend(snapshot.get(k, "?") for k in ORBIT)
    signal = getattr(obs, "signal_snapshot", {})
    values.extend(signal.get(k, "?") for k in SIGNALS)
    evidence = getattr(obs, "evidence_snapshot", {})
    values.extend(evidence.get(k, "?") for k in EVIDENCE)
    values.extend(self.details.get(k, "?") for k in LINK)
    # Compare equal windows from port open; a late recovery must not erase a silent start.
    early = "?"
    if opened is not None:
      if stream.first_fresh is not None and stream.first_fresh-opened <= 30:
        early = "fresh"
      elif stream.listen_s >= 30:
        early = "buffered_only" if stream.discarded else "zero_bytes"
    values.append(early)
    if not valid_row(FIELDS, values):
      raise ValueError("invalid history record")
    record = dict(zip(FIELDS, values, strict=True))
    if self.last == record:
      return
    lines = ["\t".join(FIELDS), *("\t".join(row[k] for k in FIELDS) for row in self.rows), "\t".join(values)]
    # Adding unknown columns to an older, nearly full table must not make it unreadable.
    while len(lines) > 2 and sum(len(line)+1 for line in lines) > MAX_BYTES:
      lines.pop(1)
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


def orbit_report(rows):
  """Passive, cumulative evidence only. The fourth distinct ID is not a fix criterion."""
  out = []
  for i, row in enumerate(rows[-10:], max(1, len(rows)-9)):
    if all(row[k] == "?" for k in (*ORBIT, "xtra_age_h")):
      continue
    if not out:
      out.extend(["軌道觀察（截至原生首定位或最後觀察，僅列有新欄位的趟次）",
                  "順序 XTRA起算至啟動(h) 首顆(s) 第4顆(s) 報告數 XTRA/累計 首定位採用 新量測峰值 原始正增量 最長階段(s)"])
    out.append(" ".join([str(i), row["xtra_age_h"], row["poly1_s"], row["poly4_s"], row["poly_reports"], row["xtra_sv"]+"/"+row["poly_sv"],
                         row["used_fix"], row["fresh_peak"], row["gps_err"]+"/"+row["glo_err"], wait_stage(row)]))
  if out:
    out.append("軌道按不同衛星累計，非同時可用；XTRA 來源不代表用於解算。首定位採用＝GPS/GLONASS/北斗，原始正增量＝GPS/GLONASS，非錯誤次數。")
  return out


def evidence_report(row):
  out = []
  if any(row[k] != "?" for k in EVIDENCE):
    out.append("最新星系｜首定位前 XTRA/軌道累計｜首軌道(s)｜原生有效定位首次採用(s，含後續)")
    for p, name in SYSTEMS:
      out.append(f"{name} {row[p+'_xtra_sv']}/{row[p+'_poly_sv']} {row[p+'_poly_s']} {row[p+'_used_s']}")
    good, total = row["parity_good"], row["parity_total"]
    ratio = f"{int(good)/int(total):.1%}" if good.isdigit() and total.isdigit() and 0 < int(total) >= int(good) else "?"
    out.append(f"GPS DR 追蹤中新量測 goodParity={good}/{total}（{ratio}）｜原始升/降 {row['gps_up']}/{row['gps_down']} 次" +
               f"｜+256/-256 {row['gps_p256']}/{row['gps_m256']} 次")
  return out


def link_report(rows):
  row = rows[-1]
  out = []
  if any(row[k] != "?" for k in (*LINK, "nmea_30")):
    out.append(f"最新通訊：XTRA 逾時階段={row['timeout_at']} 耗時(ms)={row['timeout_ms']}｜NMEA 輸出設定={row['outport_ack']}" +
               f"｜GNSS 啟動={row['start_ack']}｜開埠後 30 秒={row['nmea_30']}")
  groups = {True: [], False: []}
  for r in rows:
    if r["run"] != "1" or r["boot"] == "?" or r["nmea_30"] not in ("fresh", "zero_bytes", "buffered_only"):
      continue
    if r["timeout_at"] != "?":
      groups[True].append(r["nmea_30"])
    elif r["xtra"] in ("current", "loaded", "reloaded", "rtc_reloaded", "cell_reloaded", "can_reloaded", "time_only") and r["time_ack"] in ("OK", "recent"):
      groups[False].append(r["nmea_30"])
  if any(groups.values()):
    counts = [f"{label} {len(g)-g.count('fresh')}/{len(g)}" for label, g in zip(("XTRA 逾時", "輔助成功"), groups.values(), strict=True) if g]
    out.append("首趟開埠後 30 秒無新資料／可判定趟數：" + "｜".join(counts) + "（僅供比對，不代表因果）")
  return out


def signal_report(row):
  """First sightings, not state durations. DR satellites may report several times per second."""
  if all(row[k] == "?" for k in SIGNALS):
    return []

  def stages(prefix):
    return "/".join(row[f"{prefix}_{k}"] for k in STAGES)

  out = ["最新一趟：首次觀察秒數（截至原生首定位或最後觀察）",
         f"一般量測 搜尋/搜尋確認/追蹤：GPS {stages('gps')}｜GLONASS {stages('glo')}",
         "DR 星系 非零訊號 搜尋/搜尋確認/追蹤 首筆合格 總筆/新量測/合格"]
  for p, label in DR_SOURCES:
    counts = "/".join(row[f"{p}_{k}"] for k in DR_COUNTS)
    out.append(" ".join([label, row[p+"_signal_s"], stages(p), row[p+"_usable_s"], counts]))
  out.append("合格＝追蹤中且訊號非零的新量測，排除不可用或暫定。筆數不是衛星顆數，也不代表採用。")
  out.append(f"EG25 時鐘重置計數：{row['reset_first']} → {row['reset_last']}｜增量 {row['reset_delta']}｜計數倒退 {row['reset_breaks']} 次")
  return out


def wait_stage(row):
  """Identify the longest observed interval, not the cause of a delay."""
  track, src, fix = (float(row[k]) if re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]+)?", row[k]) else None
                     for k in ("track_s", "src2_s", "diag_s"))
  if fix is None:
    return "未見來源2" if src is None else "已見來源2未定位"
  if src is None or src > fix:
    return "?"
  spans = {"首追蹤前": track, "追蹤至來源2": src-track} if track is not None and track <= src else {"來源2前": src}
  spans["來源2至定位"] = fix-src
  stage, duration = max(spans.items(), key=lambda item: item[1])
  return f"{stage}:{duration:.1f}"


def reset_report(rows):
  for row in reversed(rows):
    reason = row["xtra_reason"]
    if row["timeout_at"] in ("qlts_0", "qlts_1"):
      detail = "基地台時間查詢逾時"
    elif row["time_source"] == "can_hint":
      detail = {"can_no_valid_proof": "無有效已確認快取", "can_empty_24h": "車鐘備援，雙空窗",
                "can_not_empty_pair": "注時後未確認空窗"}.get(reason, reason)
    elif row["time_source"] == "cell_hint" or reason.startswith("reset_cell_") or reason == "reset_no_cell_time":
      detail = {"reset_no_cell_time": "無可用基地台時間", "reset_cell_inconsistent": "校時時間或時區不符",
                "reset_cell_rejected": "模組拒絕時間查詢", "reset_cell_unavailable": "無法取得基地台時間",
                "cell_no_valid_proof": "無符合有效期的已確認快取", "cell_over_24h": "距上次校時超過 24 小時",
                "cell_no_empty_pair": "未確認模組空窗"}.get(reason, reason)
    else:
      continue
    return [f"最近 RTC 倒退備援：{row['boot'][-4:]} 第{row['run']}次 {row['time_source']}/{row['time_ack']} {row['xtra']}（{detail}）",
            "cell_hint＝基地台估時（非系統校時），cell_reloaded＝本機星曆回讀相符，非解算採用證明。",
            "can_hint＝Sharan 車鐘估時，can_reloaded＝已核對本機星曆，不代表解算採用。"]
  return []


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
  out.extend(orbit_report(rows))
  out.extend(evidence_report(newest))
  out.append("啟動前：rtc_hint＝RTC 估時，OK＝注時獲回覆，recent＝沿用注時；time_only＝僅注時，current＝已有有效期，reloaded＝重載已核對，" +
             "rtc_reloaded＝RTC 離線重載已核對，pending＝待確認。")
  if newest["xtra_reason"] != "?":
    out.append(f"最新 XTRA 原因：{newest['xtra_reason']}")
  out.extend(reset_report(rows[-10:]))
  out.extend(link_report(rows))
  out.extend(signal_report(newest))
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
