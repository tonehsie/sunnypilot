"""Host-only compiler for the reviewed Taiwan master table. No geocoding or inferred headings."""
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from .build_points import camera_road
from .matcher import Matcher

ROOT = Path(__file__).resolve().parent
KINDS = {"警52": "sign", "區間測速": "section", "移動式測速": "mobile", "移動式測速路段（不定點）": "mobile",
         "固定測速": "fixed", "科技執法": "tech", "測速執法（未分型）": "listed", "固定式闖紅燈": "red"}
FIELDS = {"ID", "類別", "本次類別", "地圖緯度", "地圖經度", "歸戶後工作角度", "歸戶後地點", "速限", "修正後速限",
          "各表速限", "速限判定", "取締項目", "迄點緯度", "迄點經度", "基準行向", "原方向", "本次列別"}
FIELDS.update(f"分向{i}{key}" for i in "一二三四" for key in ("角度", "位置"))


def headings(text):
  result = []
  for token in re.split("[;、]", text.strip()) if text.strip() else []:
    match = re.fullmatch(r"(?:[東西南北]+往[東西南北]+\s+)?(\d{1,3})°?", token.strip())
    if not match or int(match[1]) >= 360:
      raise ValueError(f"bad work heading: {token}")
    result.append(int(match[1]))
  return result


def coords(a, b):
  lat, lon = float(a), float(b)
  if not (20 <= lat <= 27 and 117 <= lon <= 124):
    raise ValueError("bad coordinates")
  return lat, lon


def category(row):
  kind = KINDS[row["本次類別"] or row["類別"]]
  if kind == "fixed" and "闖紅燈" in row["取締項目"]:
    return "combined" if re.search("超速|測速", row["取締項目"]) else "red"
  return kind


def limit_for(row, kind):
  text = row["修正後速限"] or row["速限"]
  if kind in ("sign", "red") or not text or "/" in text or "待核" in row["速限判定"] or "｜" in row["各表速限"]:
    return 0
  if not text.isdecimal() or int(text) not in range(20, 121, 5):
    raise ValueError(f"unexpected speed limit: {text}")
  return int(text)


def sites(row, kind):
  start = coords(row["地圖緯度"], row["地圖經度"])
  angles = headings(row["歸戶後工作角度"])
  # Explicit per-approach positions supersede a junction's representative pin.
  split = defaultdict(list)
  for i in "一二三四":
    value, position = row[f"分向{i}角度"], row[f"分向{i}位置"]
    if value or position:
      direction, = headings(value)
      split[coords(*position.split(","))].append(direction)
  if row["分向二位置"]:
    if set(angles) != {h for group in split.values() for h in group}:
      raise ValueError("directional positions disagree with the reviewed headings")
    return list(split.items())
  if kind == "section" and row["迄點緯度"] and len(set(angles)) == len(angles) == 2 and "雙向" in row["基準行向"] + row["原方向"]:
    return [(start, angles[:1]), (coords(row["迄點緯度"], row["迄點經度"]), angles[1:])]
  return [(start, angles)]


def compile_rows(rows):
  points, ends, seen = {}, set(), set()
  limits = defaultdict(set)
  missing, split_count, expanded = [], 0, 0
  for row in rows:
    name = row["ID"]
    if not name or name in seen or None in row or any(row[k] is None for k in FIELDS):
      raise ValueError(f"invalid or repeated master ID: {name}")
    seen.add(name)
    kind = category(row)
    src = name.partition("-")[0]
    if src == "USER" and kind == "sign" and row["本次列別"] == "回報參考":
      src = "reported"
    elif not src.isdecimal() or (src == "169929") != (kind == "sign"):
      raise ValueError(f"unexpected source: {name}")
    if not row["地圖緯度"] and not row["地圖經度"]:
      missing.append(name)
      continue
    if kind == "section" and (row["迄點緯度"] or row["迄點經度"]):
      ends.add(coords(row["迄點緯度"], row["迄點經度"]))
    road = None if kind == "sign" else camera_road(row["歸戶後地點"])
    limit = limit_for(row, kind)
    entries = sites(row, kind)
    split_count += len(entries) > 1
    expanded += len(entries)
    for (lat, lon), group in entries:
      dirs = sorted(set(group))
      key = (lat, lon, kind, tuple(dirs), src, road)
      points.setdefault(key, [lat, lon, kind, dirs, limit, src] + ([road] if road else []))
      limits[key].add(limit)
  if not points:
    raise ValueError("empty master index")
  conflicts = []
  for key, values in limits.items():
    if len(values) > 1:
      points[key][4] = 0
      conflicts.append({"point": points[key], "input_limits": sorted(values)})
  data = list(points.values())
  Matcher(data)
  ends.difference_update((r[0], r[1]) for r in data if r[2] == "section")
  report = dict(input=len(seen), located=len(seen)-len(missing), missing_position_ids=missing,
                split_rows=split_count, expanded=expanded, active=len(data), merged=expanded-len(data),
                limit_conflicts=conflicts, map_only_section_ends=len(ends),
                by_kind=dict(Counter(x[2] for x in data)), direction_counts=dict(Counter(len(x[3]) for x in data)),
                road_classes=dict(Counter(x[6] if len(x) > 6 else "ordinary" for x in data if x[2] != "sign")))
  return data, sorted(ends), report


def build(source, out):
  with source.open(encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f, strict=True)
    if not reader.fieldnames or not FIELDS.issubset(reader.fieldnames) or len(set(reader.fieldnames)) != len(reader.fieldnames):
      raise ValueError("unexpected master columns")
    data, ends, report = compile_rows(reader)
  report.update(source=source.name, source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
  for name, values in (("points", data), ("section_ends", ends)):
    blob = json.dumps(values, separators=(",", ":"), allow_nan=False).encode()
    report[name+"_sha256"] = hashlib.sha256(blob).hexdigest()
    (out / (name+".json")).write_bytes(blob)
  (out / "csv-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")


if __name__ == "__main__":
  import argparse
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("source", type=Path)
  parser.add_argument("--out", type=Path, default=ROOT)
  args = parser.parse_args()
  build(args.source, args.out)
