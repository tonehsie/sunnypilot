"""Local tangent plane in metres; map is north-up before display rotation."""
import math

SIZE = 1024
MPP = 2.0
LEVELS = (MPP, 3.5, 5.25)  # metres per source pixel; image upload stays at 1024 x 1024
METRES = 111320.0
SPEED_RANGES = ((30., 350.), (50., 500.), (70., 700.), (90., 900.), (110., 1200.))
MAX_DRIFT = 375.


def forward_range(speed_ms):
  """Target distance in metres (speed from carState or GPS, not the speed limit)."""
  kph = speed_ms * 3.6
  if kph <= SPEED_RANGES[0][0]:
    return SPEED_RANGES[0][1]
  for (v0, d0), (v1, d1) in zip(SPEED_RANGES, SPEED_RANGES[1:]):
    if kph <= v1:
      return d0 + (d1 - d0) * (kph - v0) / (v1 - v0)
  return SPEED_RANGES[-1][1]


def patch_level(target, current):
  # Hysteresis keeps speed noise near a boundary from spawning repeated workers.
  if target > 740 or (current == LEVELS[2] and target > 650):
    return LEVELS[2]
  if target > 390 or (current != LEVELS[0] and target > 355):
    return LEVELS[1]
  return LEVELS[0]


def viewport(width, height, ahead, mpp, drift):
  """Return vehicle y, pixels/metre and actual range. Never expose the texture edge, even mid-turn."""
  y = height * .75
  forward_px = y - 40.  # allow space above the target for the point symbol
  available = SIZE * mpp / 2 - drift - 2*mpp
  max_range = forward_px * available / math.hypot(width/2, y)
  shown = min(ahead, max_range)
  return y, forward_px / shown, shown


def offset(lat, lon, a, b):
  return (b - lon) * METRES * math.cos(math.radians(lat)), (a - lat) * METRES


def smooth_course(previous, bearing, dt):
  """Smooth map rotation along the shorter arc, never across a break in rendering."""
  if previous is None or dt is None or not 0 <= dt <= .5:
    return bearing % 360
  delta = (bearing - previous + 180) % 360 - 180
  return (previous + delta * -math.expm1(-dt / .14)) % 360


def screen_delta(east, north, bearing):
  r = math.radians(bearing)
  c, s = math.cos(r), math.sin(r)
  return east * c - north * s, -east * s - north * c


def tile_path(root, a, b):
  lat, lon = a / 4, b / 4
  return root / str(a // 8 * 2) / str(b // 8 * 2) / f"{lat:.6f}_{lon:.6f}_{lat+.25:.6f}_{lon+.25:.6f}"
