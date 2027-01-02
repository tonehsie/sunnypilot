"""Read-only, on-demand EG25 first-fix comparison. Not imported by any daemon."""
import json
import re
import sys
from collections import deque
from pathlib import Path

FIELDS = ("boot", "receiver", "track_s", "known_s", "four_s", "first2_s", "sv_tracked",
          "sv_known", "sv_candidates", "sv_blocked", "sv_flagged", "peak_candidates")
LABELS = ("開機至定位(s)", "接收至定位(s)", "首追蹤(s)", "首顆時間已知(s)", "首次四顆候選(s)", "首筆來源2(s)",
          "追蹤", "時間已知", "候選", "不可用或暫定", "干擾或多路徑旗標", "候選峰值")


def messages(lines, prefix):
  for line in lines:
    if prefix not in line:
      continue
    try:
      entry = json.loads(line)
    except ValueError:
      continue
    if not isinstance(entry, dict):
      continue
    msg = entry.get("msg$s", entry.get("msg"))
    if isinstance(msg, str) and msg.startswith(prefix):
      yield msg


def fixes(lines):
  for msg in messages(lines, "EG25 health: first fix "):
    fields = dict(re.findall(r"\b(\w+)=([0-9]{1,8}(?:\.[0-9]{1,4})?)s?(?=\s|$)", msg))
    if "receiver" in fields:
      yield {k: fields.get(k, "?") for k in FIELDS}


def compare(rows):
  if not rows:
    return "沒有可比較的首次定位紀錄。"
  detailed = [r for r in rows if r["sv_candidates"] != "?"]
  # Prefer comparable snapshots, not a legacy record with no satellite flags.
  pool = detailed if len(detailed) >= 2 else rows
  ordered = sorted(pool, key=lambda row: float(row["receiver"]))
  pair = [ordered[0], ordered[-1]] if len(ordered) > 1 else [ordered[0]]
  title = "項目 | 最快 | 最慢" if len(pair) == 2 else "項目 | 單次"
  output = [f"有效首次定位 {len(rows)} 趟，含衛星快照 {len(detailed)} 趟，取 {len(pool)} 趟比較。?＝未知", title]
  for key, name in zip(FIELDS, LABELS, strict=True):
    output.append(" | ".join([name] + [row[key] for row in pair]))
  return "\n".join(output)


def swaglog():
  for path in sorted(Path("/data/log").glob("swaglog.*")):
    try:
      if path.is_file() and not path.is_symlink():
        with path.open(errors="replace") as stream:
          yield from stream
    except OSError:
      continue


def timing(lines):
  from openpilot.system.qcomgpsd.fix_history import read_rows
  from openpilot.system.qcomgpsd.pq_clock import status
  out = ["EG25 最近 10 次開機首趟（秒）｜?＝未觀察到", "開機 時源/注時 XTRA 開機至監測 監測至原生首定位 開機至原生首定位"]
  try:
    first = [r for r in read_rows() if r["run"] == "1" and r["boot"] != "?"]
  except (OSError, ValueError):
    out.append("無法讀取開機紀錄。")
  else:
    if not first:
      out.append("尚無首趟紀錄。")
    for row in first[-10:]:
      start, fix = (row[k] if re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]+)?", row[k]) else "?" for k in ("start_s", "diag_s"))
      total = "?" if "?" in (start, fix) else f"{float(start)+float(fix):.1f}"
      out.append(f"{row['boot'][-4:]} {row['time_source']}/{row['time_ack']} {row['xtra']} {start} {fix} {total}")

  # Different retention periods and no common ID: never pair by row order.
  starts, checks, clocks = deque(maxlen=10), deque(maxlen=10), deque(maxlen=10)
  history = None
  keys = ("prestart_ms", "wait_ms", "time_ack_ms", "upload_ms", "load_ack_ms", "readback_ms")
  for msg in messages(lines, "EG25 "):
    if msg.startswith("EG25 PQ: history "):
      result = msg.split()[3:4]
      if result:
        history = {"checked": "已跨日核對", "not_qualified": "未取得合格配對", "skipped": "讀取中止",
                   "unavailable": "未能執行"}.get(result[0], history)
      continue
    if msg.startswith("EG25 health: first fix "):
      clock = re.search(r"\brx_first_s=([0-9.]+|\?) rx_run_s=([0-9.]+|\?) rx_fix_delta_ms=(-?\d+|\?)(?: |$)", msg)
      if clock:
        early = re.search(r"\brx_early_s=([0-9.]+|\?) rx_early_src=(\d+|\?) rx_early_leap=(\d+|\?) rx_early_delta_ms=(-?\d+|\?)(?: |$)", msg)
        clocks.append(" ".join(clock.groups() + (early.groups() if early else ("?",)*4)))
      continue
    if not msg.startswith("EG25 XTRA: "):
      continue
    fields = dict(re.findall(r"\b(\w+)=([0-9]{1,9}|\?)(?=\s|$)", msg))
    if msg.startswith("EG25 XTRA: prestart summary ") and "prestart_ms" in fields:
      starts.append(" ".join(fields.get(k, "?") for k in keys))
    elif msg.startswith(("EG25 XTRA: deferred confirmed ", "EG25 XTRA: deferred retry ")) and "age_ms" in fields:
      result = "確認" if msg.startswith("EG25 XTRA: deferred confirmed ") else "待重試"
      checks.append(f"{result} {fields.get('step', '?')} {fields['age_ms']}")
  out.append(status())
  if history:
    out.append(f"最近一次歷史補學習：{history}（非本次啟動結果）")
  out.append("近期日誌（毫秒，與上表不逐列對應）")
  if starts:
    out.extend(["啟動前總計 等校時 注時回覆 RAM上傳 星曆載入回覆 載入至回讀確認", *starts])
  if checks:
    out.extend(["延後回讀 第幾次 距載入回覆", *checks])
  if clocks:
    out.extend(["首定位時：首見(s) 連續(s) 末筆差(ms) 最早穩定(s) 時源碼 閏秒 早期差(ms)", *clocks,
                "早期差＝最早穩定時間推算至首定位時，減原生 GPS 時間；兩者同源，僅供觀察。"])
  if not starts and not checks and not clocks:
    out.append("尚無計時日誌。")
  return "\n".join(out)


def main():
  from openpilot.system.qcomgpsd.fix_history import report
  if "--boots" in sys.argv[1:]:
    print(report())
    return
  if "--timing" in sys.argv[1:]:
    print(timing(swaglog()))
    return
  rows = deque(fixes(swaglog()), maxlen=20)
  print(compare(rows))
  print(report())


if __name__ == "__main__":
  main()
