"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import raylib_nb as rl

from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.common.hardware import HARDWARE
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget


class RoadNameRenderer(Widget):
  def __init__(self):
    super().__init__()
    self.road_name = ""
    self.is_metric = False
    self.font_demi = gui_app.font(FontWeight.SEMI_BOLD)
    self.large = HARDWARE.get_device_type() == "tizi"

  def header_height(self):
    return 122 if self.large and self.road_name and ui_state.road_name_toggle else 0

  def update(self):
    sm = ui_state.sm
    if not ui_state.received_since_started("carState"):
      return

    self.is_metric = ui_state.is_metric

    if sm.updated["liveMapDataSP"]:
      lmd = sm["liveMapDataSP"]
      self.road_name = lmd.roadName

  def _render(self, rect: rl.Rectangle):
    if not self.road_name or not ui_state.road_name_toggle:
      return

    # Leave the cruise/limit badges and right-side controls unobstructed.
    height = self.header_height() or 60
    available = max(200, rect.width - (1040 if self.large else 40))
    text = self.road_name
    size = 92 if self.large else 46
    sz = measure_text_cached(self.font_demi, text, size)
    if self.large and sz.x > available - 40:
      size = max(62, int(size * (available - 40) / sz.x))
      sz = measure_text_cached(self.font_demi, text, size)
    if sz.x > available - 40:
      lo, hi = 0, len(text)
      while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure_text_cached(self.font_demi, text[:mid] + "...", size).x <= available - 40:
          lo = mid
        else:
          hi = mid - 1
      text = text[:lo] + "..."
      sz = measure_text_cached(self.font_demi, text, size)
    width = min(available, max(200, sz.x + 40))
    road_rect = rl.Rectangle(rect.x + (rect.width-width)/2, rect.y - 4, width, height)
    rl.draw_rectangle_rounded(road_rect, 0.2, 10, rl.Color(0, 0, 0, 190 if self.large else 120))
    origin = rl.Vector2(road_rect.x + road_rect.width / 2 - sz.x / 2, road_rect.y + road_rect.height / 2 - sz.y / 2)
    rl.draw_text_ex(self.font_demi, text, origin, size, 0, rl.Color(255, 255, 255, 255 if self.large else 200))
