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
  from .geometry import LEVELS, METRES, MPP, SIZE, tile_path
else:  # Spawned as a file: no import of the UI, messaging, or graphics driver.
  from geometry import LEVELS, METRES, MPP, SIZE, tile_path

HERE = Path(__file__).resolve().parent
OFFLINE = Path("/data/media/0/osm/offline")
POINTS = HERE.parent / "tw_alerts" / "points.json"
BG = (24, 36, 47)
SIGN = (255, 200, 70)
CAMERA = (255, 102, 100)
SECTION = (194, 151, 255)


def render(root, points, lat, lon, mpp=MPP):
  if not (20 <= lat <= 27 and 117 <= lon <= 124):
    raise ValueError("outside Taiwan coverage")
  if mpp not in LEVELS:
    raise ValueError("unsupported patch level")
  schema = capnp.load(str(HERE / "offline.capnp"))
  mx = METRES * math.cos(math.radians(lat))
  half_m = SIZE * mpp / 2
  dy, dx = half_m / METRES, half_m / mx
  south, west, north, east = lat-dy, lon-dx, lat+dy, lon+dx
  center = tile_path(root, math.floor(lat*4), math.floor(lon*4))
  if not center.is_file():
    raise FileNotFoundError(center)
  im = Image.new("RGB", (SIZE, SIZE), BG)
  draw = ImageDraw.Draw(im)
  def pixel(a, b):
    return (round(SIZE/2 + (b-lon)*mx/mpp), round(SIZE/2 - (a-lat)*METRES/mpp))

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
  # Preserve approximate ground widths at patch changes; zoom is controlled by the UI.
  # Outline the through roads before painting their centres so junctions stay connected.
  for paths, color, width in ((roads[0], (119, 150, 170), round(6/mpp)),
                              (roads[1], (11, 22, 33), round(10/mpp) + 2),
                              (roads[1], (237, 222, 189), round(10/mpp))):
    for line in paths:
      draw.line(line, fill=color, width=width)

  nearby = []
  # The far end of a one-way section is a map reference, not a new audio encounter.
  endpoints = points.with_name("section_ends.json")
  if endpoints.is_file():
    for a, b in json.loads(endpoints.read_bytes()):
      if south <= a <= north and west <= b <= east:
        nearby.append(("section", *pixel(a, b)))
  for a, b, kind, *_ in json.loads(points.read_bytes()):
    if south <= a <= north and west <= b <= east:
      nearby.append((kind, *pixel(a, b)))
  # Keep the pin centres unchanged. Enlarge the yellow backing only where a camera
  # would hide the sign (e.g. the two Dalin Road points are just 10 metres apart).
  cameras = [(x, y) for kind, x, y in nearby if kind != "sign"]
  radius = max(6, round(16/mpp))
  edge = 2 if mpp == MPP else 1
  for kind, x, y in sorted(nearby, key=lambda item: item[0] != "sign"):
    if kind == "sign":
      near = any((x-u)**2 + (y-v)**2 <= (radius+2)**2 for u, v in cameras)
      size = 2*radius if near else radius+1
      draw.polygon([(x, y-size), (x+size, y+size-edge), (x-size, y+size-edge)], fill=SIGN, outline=(20, 20, 20), width=edge)
    elif kind == "section":
      draw.rectangle((x-radius, y-radius, x+radius, y+radius), fill=SECTION, outline=(20, 20, 20), width=edge)
    else:
      draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=CAMERA, outline=(20, 20, 20), width=edge)
  output = io.BytesIO()
  im.save(output, "PNG", compress_level=1)
  return output.getvalue()


if __name__ == "__main__":
  resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
  os.nice(10)
  sys.stdout.buffer.write(render(OFFLINE, POINTS, float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3])))
