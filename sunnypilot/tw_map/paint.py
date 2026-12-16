"""Read-only worker. Reads a few v1.12 tiles and returns one bounded PNG on stdout."""
import io
import json
import math
import os
import resource
import sys
from pathlib import Path

from PIL import Image, ImageDraw
import capnp

if __package__:
  from .geometry import HALF_M, METRES, MPP, SIZE, tile_path
else:  # Spawned as a file: no import of the UI, messaging, or graphics driver.
  from geometry import HALF_M, METRES, MPP, SIZE, tile_path

HERE = Path(__file__).resolve().parent
OFFLINE = Path("/data/media/0/osm/offline")
POINTS = HERE.parent / "tw_alerts" / "points.json"
BG = (24, 36, 47)
SIGN = (255, 200, 70)
CAMERA = (255, 102, 100)
SECTION = (194, 151, 255)


def render(root, points, lat, lon):
  if not (20 <= lat <= 27 and 117 <= lon <= 124):
    raise ValueError("outside Taiwan coverage")
  schema = capnp.load(str(HERE / "offline.capnp"))
  mx = METRES * math.cos(math.radians(lat))
  dy, dx = HALF_M / METRES, HALF_M / mx
  south, west, north, east = lat-dy, lon-dx, lat+dy, lon+dx
  center = tile_path(root, math.floor(lat*4), math.floor(lon*4))
  if not center.is_file():
    raise FileNotFoundError(center)
  im = Image.new("RGB", (SIZE, SIZE), BG)
  draw = ImageDraw.Draw(im)
  def pixel(a, b):
    return (round(SIZE/2 + (b-lon)*mx/MPP), round(SIZE/2 - (a-lat)*METRES/MPP))

  roads = [[], []]
  for a in range(math.floor(south*4), math.floor(north*4)+1):
    for b in range(math.floor(west*4), math.floor(east*4)+1):
      path = tile_path(root, a, b)
      if not path.is_file():
        continue  # valid coastline or sparse coverage in a neighbouring tile
      if not 0 < path.stat().st_size <= 16 * 1024**2:
        raise ValueError("bad tile size")
      block = schema.Offline.from_bytes_packed(path.read_bytes(), traversal_limit_in_words=8*1024**2)
      if (block.minLat, block.minLon, block.maxLat, block.maxLon) != (a/4, b/4, (a+1)/4, (b+1)/4):
        raise ValueError("tile bounds do not match its filename")
      for way in block.ways:
        if way.minLat > north or way.maxLat < south or way.minLon > east or way.maxLon < west:
          continue
        coords = [pixel(n.latitude, n.longitude) for n in way.nodes]
        if len(coords) >= 2:
          roads[bool(way.ref) or way.lanes >= 3].append(coords)
  if not any(roads):
    raise ValueError("no local road geometry")
  for paths, color, width in zip(roads, ((124, 148, 158), (237, 202, 137)), (3, 5), strict=True):
    for line in paths:
      draw.line(line, fill=color, width=width)

  nearby = []
  for a, b, kind, *_ in json.loads(points.read_bytes()):
    if south <= a <= north and west <= b <= east:
      nearby.append((kind, *pixel(a, b)))
  # Sign under camera when both are at the same position. Do not infer direction or section endpoints.
  for kind, x, y in sorted(nearby, key=lambda item: item[0] != "sign"):
    if kind == "sign":
      draw.polygon([(x, y-9), (x+9, y+7), (x-9, y+7)], fill=SIGN, outline=(20, 20, 20), width=2)
    elif kind == "section":
      draw.rectangle((x-7, y-7, x+7, y+7), fill=SECTION, outline=(20, 20, 20), width=2)
    else:
      draw.ellipse((x-8, y-8, x+8, y+8), fill=CAMERA, outline=(20, 20, 20), width=2)
  output = io.BytesIO()
  im.save(output, "PNG", compress_level=1)
  return output.getvalue()


if __name__ == "__main__":
  resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
  os.nice(10)
  sys.stdout.buffer.write(render(OFFLINE, POINTS, float(sys.argv[1]), float(sys.argv[2])))
