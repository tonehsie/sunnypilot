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


def fixes(lines):
  for line in lines:
    if "EG25 health: first fix " not in line:
      continue
    try:
      entry = json.loads(line)
    except ValueError:
      continue
    if not isinstance(entry, dict):
      continue
    msg = entry.get("msg$s", entry.get("msg"))
    if not isinstance(msg, str) or not msg.startswith("EG25 health: first fix "):
      continue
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


def main():
  from openpilot.system.qcomgpsd.fix_history import report
  if "--boots" in sys.argv[1:]:
    print(report())
    return
  rows = deque(maxlen=20)
  for path in sorted(Path("/data/log").glob("swaglog.*")):
    try:
      if path.is_file() and not path.is_symlink():
        with path.open(errors="replace") as stream:
          rows.extend(fixes(stream))
    except OSError:
      continue
  print(compare(rows))
  print(report())


if __name__ == "__main__":
  main()
