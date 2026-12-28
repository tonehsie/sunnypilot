import raylib_nb as rl
import math
import time
from dataclasses import dataclass
from collections.abc import Callable
from openpilot.cereal import log
from openpilot.common.gps import get_gps_location_service
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight, MousePos, FONT_SCALE
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

from openpilot.selfdrive.ui.sunnypilot.layouts.sidebar import SidebarSP

SIDEBAR_WIDTH = 300
METRIC_HEIGHT = 126
METRIC_WIDTH = 240
METRIC_MARGIN = 30
FONT_SIZE = 35

SETTINGS_BTN = rl.Rectangle(50, 35, 200, 117)
HOME_BTN = rl.Rectangle(60, 860, 180, 180)

ThermalStatus = log.DeviceState.ThermalStatus
NetworkType = log.DeviceState.NetworkType


# Color scheme
class Colors:
  WHITE = rl.WHITE
  GRAY = rl.Color(84, 84, 84, 255)

  # Status colors
  GOOD = rl.WHITE
  WARNING = rl.Color(218, 202, 37, 255)
  DANGER = rl.Color(201, 34, 49, 255)

  # UI elements
  METRIC_BORDER = rl.Color(255, 255, 255, 85)
  BUTTON_NORMAL = rl.WHITE
  BUTTON_PRESSED = rl.Color(255, 255, 255, 166)


NETWORK_TYPES = {
  NetworkType.none: tr_noop("--"),
  NetworkType.wifi: tr_noop("Wi-Fi"),
  NetworkType.ethernet: tr_noop("ETH"),
  NetworkType.cell2G: tr_noop("2G"),
  NetworkType.cell3G: tr_noop("3G"),
  NetworkType.cell4G: tr_noop("LTE"),
  NetworkType.cell5G: tr_noop("5G"),
}


@dataclass(slots=True)
class MetricData:
  label: str
  value: str
  color: rl.Color

  def update(self, label: str, value: str, color: rl.Color):
    self.label = label
    self.value = value
    self.color = color


class Sidebar(Widget, SidebarSP):
  def __init__(self):
    Widget.__init__(self)
    SidebarSP.__init__(self)
    self._net_type = NETWORK_TYPES[NetworkType.none]
    self._net_strength = 0

    self._temp_status = MetricData("CPU --°C", "GPU --°C", Colors.GOOD)
    self._panda_status = MetricData("GPS", "NO DATA", Colors.DANGER)
    self._connect_status = MetricData("RAM --%", "SD --%", Colors.WARNING)
    self._gps_service = get_gps_location_service(ui_state.params)
    self._recording_audio = False

    self._home_img = gui_app.texture("images/button_home.png", HOME_BTN.width, HOME_BTN.height)
    self._flag_img = gui_app.texture("images/button_flag.png", HOME_BTN.width, HOME_BTN.height)
    self._settings_img = gui_app.texture("images/button_settings.png", SETTINGS_BTN.width, SETTINGS_BTN.height)
    self._mic_img = gui_app.texture("icons/microphone.png", 30, 30)
    self._mic_indicator_rect = rl.Rectangle(0, 0, 0, 0)
    self._font_regular = gui_app.font(FontWeight.NORMAL)
    self._font_bold = gui_app.font(FontWeight.SEMI_BOLD)

    # Callbacks
    self._on_settings_click: Callable | None = None
    self._on_flag_click: Callable | None = None
    self._open_settings_callback: Callable | None = None

  def set_callbacks(self, on_settings: Callable | None = None, on_flag: Callable | None = None,
                    open_settings: Callable | None = None):
    self._on_settings_click = on_settings
    self._on_flag_click = on_flag
    self._open_settings_callback = open_settings

  def _render(self, rect: rl.Rectangle):
    # Background
    rl.draw_rectangle_rec(rect, rl.BLACK)

    self._draw_buttons(rect)
    self._draw_network_indicator(rect)
    self._draw_metrics(rect)

  def _update_state(self):
    sm = ui_state.sm
    self._recording_audio = ui_state.recording_audio
    if sm.updated['deviceState']:
      device_state = sm['deviceState']
      self._update_network_status(device_state)
      self._update_temperature_status(device_state)
      self._update_connection_status(device_state)
      SidebarSP._update_sunnylink_status(self)
    self._update_gps_status()

  def _update_network_status(self, device_state):
    self._net_type = NETWORK_TYPES.get(device_state.networkType.raw, tr_noop("Unknown"))
    strength = device_state.networkStrength
    self._net_strength = max(0, min(5, strength.raw + 1)) if strength.raw > 0 else 0

  def _update_temperature_status(self, device_state):
    cpu_temps = [float(t) for t in device_state.cpuTempC if math.isfinite(t)]
    gpu_temps = [float(t) for t in device_state.gpuTempC if math.isfinite(t)]
    cpu_text = f"CPU {max(cpu_temps):.0f}°C" if cpu_temps else "CPU --°C"
    gpu_text = f"GPU {max(gpu_temps):.0f}°C" if gpu_temps else "GPU --°C"
    color = Colors.GOOD if device_state.thermalStatus == ThermalStatus.ok else Colors.DANGER
    self._temp_status.update(cpu_text, gpu_text, color)

  def _update_connection_status(self, device_state):
    ram_free = 100.0 - float(device_state.memoryUsagePercent)
    disk_free = float(device_state.freeSpacePercent)
    ram_free = max(0.0, min(100.0, ram_free)) if math.isfinite(ram_free) else None
    disk_free = max(0.0, min(100.0, disk_free)) if math.isfinite(disk_free) else None
    ram_text = f"RAM {ram_free:.0f}%" if ram_free is not None else "RAM --%"
    # SD is the historical label; this is internal /data free space, not an SD card.
    disk_text = f"SD {disk_free:.0f}%" if disk_free is not None else "SD --%"
    available = [value for value in (ram_free, disk_free) if value is not None]
    least_free = min(available) if available else 0.0
    color = Colors.DANGER if least_free < 10 else Colors.WARNING if least_free < 20 else Colors.GOOD
    self._connect_status.update(ram_text, disk_text, color)

  def _update_gps_status(self):
    sm = ui_state.sm
    service = self._gps_service
    if not sm.alive.get(service, False) or not sm.valid.get(service, False):
      self._panda_status.update("GPS", "NO DATA", Colors.DANGER)
      return

    gps = sm[service]
    if gps.hasFix:
      value = f"{gps.satelliteCount} SAT" if gps.satelliteCount > 0 else "CONNECTED"
      self._panda_status.update("GPS", value, Colors.GOOD)
    else:
      self._panda_status.update("GPS", "NO FIX", Colors.DANGER)

  def _handle_mouse_release(self, mouse_pos: MousePos):
    if rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), SETTINGS_BTN):
      if self._on_settings_click:
        self._on_settings_click()
    elif rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), HOME_BTN) and ui_state.started:
      if self._on_flag_click:
        self._on_flag_click()
    elif self._recording_audio and rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), self._mic_indicator_rect):
      if self._open_settings_callback:
        self._open_settings_callback()

  def _draw_buttons(self, rect: rl.Rectangle):
    mouse_pos = rl.get_mouse_position()
    mouse_down = self.is_pressed and rl.is_mouse_button_down(rl.MouseButton.MOUSE_BUTTON_LEFT)

    # Settings button
    settings_down = mouse_down and rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), SETTINGS_BTN)
    tint = Colors.BUTTON_PRESSED if settings_down else Colors.BUTTON_NORMAL
    rl.draw_texture_ex(self._settings_img, rl.Vector2(SETTINGS_BTN.x, SETTINGS_BTN.y), 0.0, 1.0, tint)

    # Home/Flag button
    flag_pressed = mouse_down and rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), HOME_BTN)
    button_img = self._flag_img if ui_state.started else self._home_img
    button_pos = rl.Vector2(HOME_BTN.x, HOME_BTN.y)
    icon_opacity = 1.0

    if gui_app.sunnypilot_ui():
      button_img, button_pos, icon_opacity = SidebarSP._get_home_icon(self, button_img)

    tint = Colors.BUTTON_PRESSED if (ui_state.started and flag_pressed) else Colors.BUTTON_NORMAL
    if icon_opacity < 1.0:
      tint = rl.Color(tint.r, tint.g, tint.b, int(255 * icon_opacity))
    rl.draw_texture_ex(button_img, button_pos, 0.0, 1.0, tint)

    # Microphone button
    if self._recording_audio:
      self._mic_indicator_rect = rl.Rectangle(rect.x + rect.width - 130, rect.y + 245, 75, 40)

      mic_pressed = mouse_down and rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), self._mic_indicator_rect)
      bg_color = rl.Color(Colors.DANGER.r, Colors.DANGER.g, Colors.DANGER.b, int(255 * 0.65)) if mic_pressed else Colors.DANGER

      rl.draw_rectangle_rounded(self._mic_indicator_rect, 1, 10, bg_color)
      rl.draw_texture_ex(self._mic_img, rl.Vector2(self._mic_indicator_rect.x + (self._mic_indicator_rect.width - self._mic_img.width) / 2,
                         self._mic_indicator_rect.y + (self._mic_indicator_rect.height - self._mic_img.height) / 2), 0.0, 1.0, Colors.WHITE)

  def _draw_network_indicator(self, rect: rl.Rectangle):
    # Signal strength dots
    x_start = rect.x + 58
    y_pos = rect.y + 196
    dot_size = 27
    dot_spacing = 37

    for i in range(5):
      color = Colors.WHITE if i < self._net_strength else Colors.GRAY
      x = int(x_start + i * dot_spacing + dot_size // 2)
      y = int(y_pos + dot_size // 2)
      rl.draw_circle(x, y, dot_size // 2, color)

    # Taiwan date/time (UTC+8), independent of the device timezone setting.
    text_y = rect.y + 247
    text_pos = rl.Vector2(rect.x + 30, text_y)
    clock_text = time.strftime("%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600))
    rl.draw_text_ex(self._font_regular, clock_text, text_pos, FONT_SIZE, 0, Colors.WHITE)

  def _draw_metrics(self, rect: rl.Rectangle):
    if gui_app.sunnypilot_ui():
      metrics, start_y, spacing = SidebarSP._draw_metrics_w_sunnylink(self, rect, self._temp_status, self._panda_status, self._connect_status)
      for idx, metric in enumerate(metrics):
        self._draw_metric(rect, metric, start_y + idx * spacing)

      return

    metrics = [(self._temp_status, 338), (self._panda_status, 496), (self._connect_status, 654)]

    for metric, y_offset in metrics:
      self._draw_metric(rect, metric, rect.y + y_offset)

  def _draw_metric(self, rect: rl.Rectangle, metric: MetricData, y: float):
    metric_rect = rl.Rectangle(rect.x + METRIC_MARGIN, y, METRIC_WIDTH, METRIC_HEIGHT)
    # Draw colored left edge (clipped rounded rectangle)
    edge_rect = rl.Rectangle(metric_rect.x + 4, metric_rect.y + 4, 100, 118)
    rl.begin_scissor_mode(int(metric_rect.x + 4), int(metric_rect.y), 18, int(metric_rect.height))
    rl.draw_rectangle_rounded(edge_rect, 0.3, 10, metric.color)
    rl.end_scissor_mode()

    # Draw border
    rl.draw_rectangle_rounded_lines_ex(metric_rect, 0.3, 10, 2, Colors.METRIC_BORDER)

    # Draw label and value
    labels = [tr(metric.label), tr(metric.value)]
    text_y = metric_rect.y + (metric_rect.height / 2 - len(labels) * FONT_SIZE * FONT_SCALE)
    for text in labels:
      text_size = measure_text_cached(self._font_bold, text, FONT_SIZE)
      text_y += text_size.y
      text_pos = rl.Vector2(
        metric_rect.x + 22 + (metric_rect.width - 22 - text_size.x) / 2,
        text_y
      )
      rl.draw_text_ex(self._font_bold, text, text_pos, FONT_SIZE, 0, Colors.WHITE)
