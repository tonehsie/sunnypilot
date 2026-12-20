"""A single coarse tile hint. Never publish this as a position or use it for alerts."""
import json
import math
import tempfile
from pathlib import Path

HINT = Path("/data/sunnypilot-gnss/parking.json")


def save_hint(point):
  try:
    HINT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=HINT.parent, mode="w", delete=False) as tmp:
      try:
        json.dump([round(v, 3) for v in point], tmp, allow_nan=False)
        tmp.flush()
        Path(tmp.name).replace(HINT)
      finally:
        Path(tmp.name).unlink(missing_ok=True)
  except (OSError, ValueError):
    pass


def load_hint():
  try:
    with HINT.open("rb") as f:
      lat, lon = json.loads(f.read(128))
    if 20 <= lat <= 27 and 117 <= lon <= 124 and math.isfinite(lat + lon):
      return lat, lon
  except (OSError, ValueError, TypeError, OverflowError):
    pass
  return None
