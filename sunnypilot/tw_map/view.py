"""Optional 3X display layer; no publishers, controls or network requests."""
import math
import os
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pyray as rl

from openpilot.common.swaglog import cloudlog
from openpilot.system.ui.lib.application import gui_app, font_fallback
from openpilot.system.ui.lib.text_measure import measure_text_cached
from ..tw_alerts.audio import gps_input, GPS_SERVICES, FRESH
from .geometry import MAX_DRIFT, SIZE, MPP, forward_range, offset, patch_level, screen_delta, smooth_course, viewport
from .parking import load_hint, save_hint


def fresh_fix(sm, now):
  for service in GPS_SERVICES:
    if sm.alive.get(service) and sm.valid.get(service) and 0 <= now-sm.recv_time[service] < FRESH:
      fix = gps_input(sm[service], service)
      if fix is not None:
        return fix[0]
  return None


def build_patch(lat, lon, mpp):
  # Cap'n Proto is native code. A bad tile, even a native abort, must not terminate the UI.
  worker = str(Path(__file__).resolve().with_name("paint.py"))
  proc = subprocess.run([sys.executable, "-B", worker, str(lat), str(lon), str(mpp)], capture_output=True, timeout=10, check=False)
  if proc.returncode or not 0 < len(proc.stdout) <= 4 * 1024**2:
    raise ValueError(f"road tile worker: {proc.returncode} {proc.stderr[-300:]!r}")
  return proc.stdout


def preload():
  try:
    point = load_hint()
    if point is not None:
      return point, build_patch(*point, MPP)
  except Exception:
    pass  # missing/outdated tiles are never a live-map error
  return None


def background_priority():
  # Linux threads inherit the real-time UI policy and CPU mask. Demote this thread
  # BEFORE it launches Python, so the decoder and its imports never run at UI priority.
  if sys.platform == "linux":
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    os.setpriority(os.PRIO_PROCESS, 0, 10)
    try:
      os.sched_setaffinity(0, {0, 1, 2, 3})
    except OSError:
      pass  # the device may temporarily have these cores offline


def label(text, cx, cy, size, width, color=rl.WHITE):
  font = font_fallback(gui_app.font(), text)
  bounds = measure_text_cached(font, text, size)
  if bounds.x > width:
    size = max(1, int(size * width / bounds.x))
    bounds = measure_text_cached(font, text, size)
  rl.draw_text_ex(font, text, rl.Vector2(cx-bounds.x/2, cy-bounds.y/2), size, 0, color)


def switch_icon(cx, cy, camera):
  # A road-sign silhouette like the speed-limit badge, with a distinct blue rim.
  c = rl.Vector2(cx, cy)
  ink = rl.Color(16, 52, 81, 255)
  blue = rl.Color(25, 118, 198, 255)
  rl.draw_circle_v(c, 87, rl.Color(8, 24, 38, 210))
  rl.draw_circle_v(c, 82, rl.WHITE)
  rl.draw_ring(c, 64, 78, 0, 360, 64, blue)
  if camera:
    rl.draw_rectangle_rounded(rl.Rectangle(cx-24, cy-36, 48, 20), .5, 8, ink)
    rl.draw_rectangle_rounded(rl.Rectangle(cx-46, cy-26, 92, 60), .3, 8, ink)
    lens = rl.Vector2(cx, cy+4)
    rl.draw_circle_v(lens, 22, rl.WHITE)
    rl.draw_circle_v(lens, 15, blue)
    rl.draw_circle_v(rl.Vector2(cx+32, cy-14), 4, rl.WHITE)
  else:
    # Folded paper map. No emoji/font fallback or additional image assets.
    corners = [(-42, -26), (-14, -37), (14, -26), (42, -37), (42, 26), (14, 37), (-14, 26), (-42, 37)]
    p = [rl.Vector2(cx+x, cy+y) for x, y in corners]
    for i, a in enumerate(p):
      rl.draw_line_ex(a, p[i-1], 6, ink)
      rl.draw_circle_v(a, 3, ink)
    for i in (1, 2):
      rl.draw_line_ex(p[i], p[7-i], 5, ink)
    pin = rl.Vector2(cx, cy-10)
    rl.draw_circle_v(pin, 22, rl.WHITE)
    rl.draw_circle_v(pin, 18, blue)
    rl.draw_triangle(rl.Vector2(cx-16, cy-2), rl.Vector2(cx, cy+23), rl.Vector2(cx+16, cy-2), blue)
    rl.draw_circle_v(pin, 7, rl.WHITE)


class RoadMap:
  def __init__(self):
    self.requested = False
    self.generation = 0
    self.pool = self.pending = self.texture = self.anchor = self.hit = None
    self.mpp = MPP
    self.ahead = self.zoom_time = None
    self.course = None
    self.status = ""
    self.error_until = 0.
    self.warm = self.stopped = None
    self.saved_park = False

  def executor(self):
    if self.pool is None:
      self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tw-road-map", initializer=background_priority)
    return self.pool

  def trip_changed(self, started):
    if not started:
      self.reset()
    if self.warm is not None:
      self.warm.cancel()
      self.warm = None
    if started:
      self.warm = self.executor().submit(preload)
    elif self.stopped and not self.saved_park and 0 <= time.monotonic() - self.stopped[0] < 5:
      self.executor().submit(save_hint, self.stopped[1])
    self.saved_park = False
    self.stopped = None

  def remember_stop(self, sm, fix, now):
    if not (sm.alive.get("carState") and sm.valid.get("carState") and 0 <= now - sm.recv_time["carState"] < .5):
      return
    car = sm["carState"]
    if not getattr(car, "standstill", False) or not 0 <= car.vEgo < .3:
      self.stopped = None
      self.saved_park = False
      return
    if fix is not None and fix[2] < 1.5:
      self.stopped = (now, fix[:2])
      if not self.saved_park and str(getattr(car, "gearShifter", "")) == "park":
        self.executor().submit(save_hint, fix[:2])
        self.saved_park = True

  def reset(self):
    self.generation += 1
    self.requested = False
    self.anchor = self.course = self.hit = None
    self.mpp = MPP
    self.ahead = self.zoom_time = None
    self.status = ""
    self.error_until = 0.
    if self.texture is not None:
      rl.unload_texture(self.texture)
      self.texture = None
    if self.pending is not None:
      self.pending[0].cancel()  # never wait on the UI thread; generation rejects late results

  def fail(self):
    cloudlog.exception("optional TW offline road map unavailable")
    self.reset()
    self.error_until = time.monotonic() + 5

  def press(self, pos):
    if self.hit is None:
      return False
    radius = self.hit.width / 2
    if not rl.check_collision_point_circle(pos, rl.Vector2(self.hit.x + radius, self.hit.y + radius), radius):
      return False
    if self.requested:
      self.reset()
    else:
      self.requested = True
      self.error_until = 0.
    return True

  def can_offer(self, camera_ready, alert):
    if not camera_ready:
      if self.requested:
        self.reset()
      self.hit = None
      return False
    if alert is not None:
      # Native alerts temporarily own the entire view. Keep the user's selection
      # and texture; draw() still requires a fresh fix and a nearby tile on return.
      self.hit = self.course = self.zoom_time = None
      return False
    return True

  def button(self, rect):
    cx, cy = rect.x + rect.width - 334, rect.y + rect.height - 173
    self.hit = rl.Rectangle(cx-87, cy-87, 174, 174)
    switch_icon(cx, cy, self.requested)
    text = self.status if self.requested else ("無圖資／重試" if time.monotonic() < self.error_until else "")
    if text:
      rl.draw_rectangle_rounded(rl.Rectangle(cx-551, cy-48, 444, 96), .35, 8, rl.Color(12, 26, 40, 235))
      label(text, cx-329, cy, 66, 420)

  def update_texture(self, lat, lon, target):
    if self.warm is not None:
      warm, self.warm = self.warm, None
      if warm.done() and not warm.cancelled() and not warm.exception():
        result = warm.result()
        if (result and self.pending is None and self.texture is None and patch_level(target, MPP) == MPP
            and math.hypot(*offset(lat, lon, *result[0])) <= 225):
          ready = Future()
          ready.set_result(result[1])
          self.pending = ready, self.generation, result[0], MPP
      else:
        warm.cancel()
    if self.pending is not None and self.pending[0].done():
      future, generation, anchor, mpp = self.pending
      self.pending = None
      if generation == self.generation:
        data = future.result()
        image = rl.load_image_from_memory(".png", data, len(data))
        try:
          if image.width != SIZE or image.height != SIZE:
            raise ValueError("invalid road image")
          tex = rl.load_texture_from_image(image)
        finally:
          rl.unload_image(image)
        if not tex.id:
          raise ValueError("unable to upload road image")
        try:
          rl.set_texture_filter(tex, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
        except Exception:
          rl.unload_texture(tex)
          raise
        if self.texture is not None:
          rl.unload_texture(self.texture)
        self.texture, self.anchor, self.mpp = tex, anchor, mpp
    delta = offset(lat, lon, *self.anchor) if self.anchor is not None else (math.inf, math.inf)
    distance = math.hypot(*delta)
    level = patch_level(target, self.mpp)
    if self.pending is None and (distance > 225 or level != self.mpp):
      self.pending = (self.executor().submit(build_patch, lat, lon, level), self.generation, (lat, lon), level)
    return delta, distance

  def draw(self, rect, sm):
    now = time.monotonic()
    # Do not parse GPS every UI frame in the normal camera view while driving.
    stopped = sm.alive.get("carState") and getattr(sm["carState"], "standstill", False)
    fix = fresh_fix(sm, now) if self.requested or stopped else None
    self.remember_stop(sm, fix, now)
    if not self.requested:
      return False
    if fix is None:
      self.course = None
      self.ahead = self.zoom_time = None
      self.status = "GPS 等待中"
      return False
    lat, lon, speed, bearing, *_ = fix
    if speed >= 2 and math.isfinite(bearing):
      self.course = smooth_course(self.course, bearing, None if self.zoom_time is None else now - self.zoom_time)
    if sm.alive.get("carState") and sm.valid.get("carState") and 0 <= now - sm.recv_time["carState"] < .5:
      v_ego = sm["carState"].vEgo
      if math.isfinite(v_ego) and v_ego >= 0:
        speed = v_ego
    target = forward_range(speed)
    if self.zoom_time is None:
      self.ahead = target
    else:
      dt = min(.1, max(0., now - self.zoom_time))
      self.ahead += (target - self.ahead) * -math.expm1(-dt / .6)
    self.zoom_time = now
    # Fetch wider coverage early, but don't swap to a smaller area until the zoom has caught up.
    delta, distance = self.update_texture(lat, lon, max(target, self.ahead))
    if self.texture is None or distance > MAX_DRIFT:
      self.status = "載入中／返回"
      return False  # no old tile at an unrelated location

    self.status = ""
    course = self.course or 0.
    y, scale, self.ahead = viewport(rect.width, rect.height, self.ahead, self.mpp, distance)
    cx, cy = rect.x + rect.width / 2, rect.y + y
    ex, ey = screen_delta(*delta, course)
    width = SIZE * self.mpp * scale
    rl.draw_texture_pro(self.texture, rl.Rectangle(0, 0, SIZE, SIZE),
                        rl.Rectangle(cx+ex*scale, cy+ey*scale, width, width),
                        rl.Vector2(width/2, width/2), -course, rl.WHITE)
    rl.draw_circle(round(cx), round(cy), 17, rl.WHITE)
    rl.draw_circle(round(cx), round(cy), 12, rl.SKYBLUE)
    if self.course is not None:
      rl.draw_triangle(rl.Vector2(cx, cy-27), rl.Vector2(cx-9, cy-9), rl.Vector2(cx+9, cy-9), rl.SKYBLUE)
    # Match marker shapes and colors. Leave the car, right gauges, and bottom strip clear.
    width = max(420, min(820, rect.width - 900))
    base = rect.y + rect.height - 208
    rl.draw_rectangle_rounded(rl.Rectangle(cx-width/2, base, width, 132), .26, 8, rl.Color(12, 26, 40, 240))
    for i, name in enumerate(("取締", "警52", "區間")):
      x, y = cx + (i-1)*width/3 - width/10, base+36
      if i == 0:
        rl.draw_circle_v(rl.Vector2(x, y), 17, rl.Color(255, 102, 100, 255))
      elif i == 1:
        rl.draw_triangle(rl.Vector2(x, y-21), rl.Vector2(x-20, y+16), rl.Vector2(x+20, y+16), rl.Color(255, 200, 70, 255))
      else:
        rl.draw_rectangle_rec(rl.Rectangle(x-16, y-16, 32, 32), rl.Color(194, 151, 255, 255))
      label(name, x+width/8, y, 46, width/3-72)
    label("© OpenStreetMap contributors", cx, base+99, 42, width-28, rl.Color(197, 216, 233, 255))
    return True
