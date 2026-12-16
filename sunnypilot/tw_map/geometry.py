"""Local tangent plane in metres; map is north-up before display rotation."""
import math

SIZE = 1024
MPP = 2.0
HALF_M = SIZE * MPP / 2
METRES = 111320.0


def offset(lat, lon, a, b):
  return (b - lon) * METRES * math.cos(math.radians(lat)), (a - lat) * METRES


def screen_delta(east, north, bearing):
  r = math.radians(bearing)
  c, s = math.cos(r), math.sin(r)
  return east * c - north * s, -east * s - north * c


def tile_path(root, a, b):
  lat, lon = a / 4, b / 4
  return root / str(a // 8 * 2) / str(b // 8 * 2) / f"{lat:.6f}_{lon:.6f}_{lat+.25:.6f}_{lon+.25:.6f}"
