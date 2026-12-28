import ast
import importlib.util
import json
import math
import sys
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import capnp
import numpy as np
import raylib_nb as rl
from PIL import Image

from .geometry import MAX_DRIFT, METRES, MPP, SIZE, forward_range, patch_level, screen_delta, smooth_course, tile_path, viewport
from . import paint, parking


class TestPaint(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    self.points = self.root / "points.json"
    self.points.write_text("[]")
    self.fmt = capnp.load(str(paint.HERE / "offline.capnp"))

  def tile(self, a, b, lat, lon):
    path = tile_path(self.root, a, b)
    path.parent.mkdir(parents=True, exist_ok=True)
    block = self.fmt.Offline.new_message(minLat=a/4, minLon=b/4, maxLat=(a+1)/4, maxLon=(b+1)/4)
    way = block.init("ways", 1)[0]
    way.minLat, way.maxLat, way.minLon, way.maxLon = lat-.001, lat+.001, lon, lon
    n1, n2 = way.init("nodes", 2)
    n1.latitude, n1.longitude = lat-.001, lon
    n2.latitude, n2.longitude = lat+.001, lon
    path.write_bytes(block.to_bytes_packed())
    return path

  def test_edge_stitches_roads_and_paints_all_symbols(self):
    lat, lon = 24.1, 120.75
    self.tile(96, 482, lat, lon-.001)
    self.tile(96, 483, lat, lon+.001)
    self.points.write_text(json.dumps([[lat, lon, "fixed"], [lat, lon, "sign"],
                                      [lat+.002, lon, "sign"], [lat-.002, lon, "section"]]))
    data = paint.render(self.root, self.points, lat, lon)
    self.assertEqual(len(data), SIZE*SIZE*3)
    im = Image.frombytes("RGB", (SIZE, SIZE), data)
    self.assertEqual(im.size, (SIZE, SIZE))
    self.assertEqual(im.getpixel((512, 512)), paint.CAMERA)
    self.assertIn(paint.SIGN, {color for _, color in im.crop((496, 496, 528, 528)).getcolors()})
    self.assertEqual(im.getpixel((512, 512-round(.002*METRES/2))), paint.SIGN)
    self.assertEqual(im.getpixel((512, 512+round(.002*METRES/2))), paint.SECTION)
    dx = round(.001*METRES*math.cos(math.radians(lat))/2)
    for x in (512-dx, 512+dx):
      self.assertNotEqual(im.getpixel((x, 512)), paint.BG)

  def test_bad_or_missing_center(self):
    with self.assertRaises(FileNotFoundError):
      paint.render(self.root, self.points, 24.1, 120.75)
    path = self.tile(96, 483, 24.1, 120.755)
    path.write_bytes(b"")
    with self.assertRaises(ValueError):
      paint.render(self.root, self.points, 24.1, 120.75)

  def test_heading_up(self):
    for angle in (0, 90, 180, 270, 340):
      x, y = screen_delta(math.sin(math.radians(angle)), math.cos(math.radians(angle)), angle)
      self.assertAlmostEqual(x, 0.)
      self.assertAlmostEqual(y, -1.)

  def test_course_takes_short_arc_and_discards_stale_history(self):
    self.assertTrue(359 < smooth_course(359, 1, .05) < 360)
    self.assertTrue(0 < smooth_course(1, 359, .05) < 1)
    self.assertEqual(smooth_course(120, 42, None), 42)
    self.assertEqual(smooth_course(120, 42, 1.), 42)
    self.assertEqual(smooth_course(None, 360, .05), 0)
    self.assertAlmostEqual(smooth_course(smooth_course(0, 80, .05), 80, .05), smooth_course(0, 80, .1))

  def test_wider_patch_includes_distant_camera_and_map_only_end(self):
    lat, lon = 24.1, 120.8
    self.tile(96, 483, lat, lon)
    self.points.write_text(json.dumps([[lat + 1200/METRES, lon, "mobile"]]))
    self.points.with_name("section_ends.json").write_text(json.dumps([[lat - 800/METRES, lon]]))
    mpp = patch_level(1200, MPP)
    im = Image.frombytes("RGB", (SIZE, SIZE), paint.render(self.root, self.points, lat, lon, mpp))
    self.assertEqual(im.getpixel((512, 512-round(1200/mpp))), paint.CAMERA)
    self.assertEqual(im.getpixel((517, 512-round(1200/mpp))), paint.CAMERA)
    self.assertEqual(im.getpixel((512, 512+round(800/mpp))), paint.SECTION)

  def test_zoom_at_speed_and_rotated_coverage(self):
    for kph, expected in [(0, 350), (30, 350), (40, 425), (50, 500), (70, 700), (90, 900), (110, 1200), (140, 1200)]:
      target = forward_range(kph/3.6)
      self.assertAlmostEqual(target, expected)
      mpp = patch_level(target, MPP)
      for width in (1800, 2100):
        y, scale, shown = viewport(width, 1020, target, mpp, 225)
        self.assertAlmostEqual(shown, expected)
        self.assertAlmostEqual(y - scale*expected, 40)
        self.assertGreater(y, 510)
    for mpp in (2., 3.5, 5.25):
      for drift in (0, 225, MAX_DRIFT):
        y, scale, _ = viewport(2100, 1020, 1200, mpp, drift)
        self.assertLess(math.hypot(1050, y)/scale + drift, SIZE*mpp/2)
    self.assertEqual(patch_level(375, 2.), 2.)
    self.assertEqual(patch_level(375, 3.5), 3.5)
    self.assertEqual(patch_level(700, 3.5), 3.5)
    self.assertEqual(patch_level(700, 5.25), 5.25)


def ui_methods(module, name, methods, state, **extra):
  # Run the actual UI methods without importing the device's native EGL or IPC libraries.
  source = Path(__file__).resolve().parents[2] / "selfdrive" / "ui" / "onroad" / (module+".py")
  tree = ast.parse(source.read_text())
  cls = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
  code = [item for item in cls.body if isinstance(item, ast.FunctionDef) and item.name in methods]
  constants = [item for item in tree.body if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant)]
  ctx = dict(rl=rl, ui_state=state, time=NS(monotonic=lambda: 10.))
  ctx.update(extra)
  exec(compile(ast.Module(constants + code, []), str(source), "exec"), ctx)
  return NS(**{key: ctx[key] for key in methods})


class TestMapHud(unittest.TestCase):
  def setUp(self):
    self.state = NS(road_name_toggle=True, is_metric=True, hide_v_ego_ui=False)
    self.gpu = NS(Rectangle=rl.Rectangle, Vector2=rl.Vector2, Color=rl.Color,
                  draw_rectangle_rounded=Mock(), draw_text_ex=Mock())
    self.ctx = dict(rl=self.gpu, measure_text_cached=self.measure)

  @staticmethod
  def measure(font, text, size):
    return rl.Vector2(sum(.62 if char.isascii() else 1. for char in text) * size * 1.25, size * 1.25)

  def test_road_names_leave_room_for_speed_and_left_badges(self):
    road = ui_methods("../sunnypilot/onroad/road_name", "RoadNameRenderer", ["header_height", "_render"], self.state, **self.ctx)
    speed = ui_methods("../sunnypilot/onroad/speed_renderer", "SpeedRenderer", ["render"], self.state,
                       tr=str, COLORS=Mock(), FONT_SIZES=NS(current_speed=176, speed_unit=66), **self.ctx)
    hud = Mock(large=True, speed=123)
    hud.header_height = lambda: road.header_height(hud)
    for width in (1800, 2100):
      rect = rl.Rectangle(30, 30, width, 1020)
      for name in ("豐原大道", "國道三號南下往台中方向交流道出口匝道"):
        hud.road_name = name
        road._render(hud, rect)
        box = self.gpu.draw_rectangle_rounded.call_args.args[0]
        font, text, pos, size, *_ = self.gpu.draw_text_ex.call_args.args
        self.assertGreaterEqual(box.x, rect.x + 520)
        self.assertLessEqual(pos.x + self.measure(font, text, size).x, box.x + box.width)
        if name == "豐原大道":
          self.assertEqual((text, size), (name, 92))
        else:
          self.assertTrue(text.endswith("..."))
        speed.render(hud, rect, hud.header_height())
        digits, unit = self.gpu.draw_text_ex.call_args_list[-2:]
        self.assertGreaterEqual(digits.args[2].y, box.y + box.height)
        self.assertGreater(unit.args[2].x, digits.args[2].x + self.measure(None, "123", 176).x)
    self.state.road_name_toggle = False
    self.assertEqual(hud.header_height(), 0)

  def test_optional_notice_failure_leaves_native_speed_limit_rendering(self):
    class SM(dict):
      alive = valid = {"selfdriveState": True}
    self.state.sm = SM(selfdriveState=NS(alertSize=NS(raw=0)), carState=NS(vEgo=10.))
    self.state.speed_limit_mode = 1
    log = Mock()
    renderer = ui_methods("../sunnypilot/onroad/speed_limit", "SpeedLimitRenderer", ["_render"],
                          self.state, UI_CONFIG=NS(set_speed_width_metric=200, set_speed_height=200),
                          SpeedLimitMode=NS(off=0), AssistState=NS(preActive=1), cloudlog=log)
    rect = rl.Rectangle(30, 30, 1800, 1020)
    for failure in ("read", "draw"):
      hud = Mock(speed_limit_assist_state=0, speed_limit_ahead_valid=False)
      notice = hud._tw_hud
      (notice.text if failure == "read" else hud._draw_tw_notice).side_effect = RuntimeError(failure)
      renderer._render(hud, rect)
      self.assertIsNone(hud._tw_hud)
      renderer._render(hud, rect)
      notice.text.assert_called_once()
      self.assertEqual(hud._draw_sign_main.call_count, 2)
      self.assertEqual(hud._draw_ahead_info.call_count, 2)
      hud._draw_sign_main.side_effect = RuntimeError("native")
      with self.assertRaisesRegex(RuntimeError, "native"):
        renderer._render(hud, rect)
    self.assertEqual(log.exception.call_count, 2)

  def test_tw_notice_fits_below_speed_sign(self):
    renderer = ui_methods("../sunnypilot/onroad/speed_limit", "SpeedLimitRenderer", ["_draw_tw_notice"],
                          self.state, Colors=Mock(), **self.ctx)
    hud = Mock()
    sign = rl.Rectangle(314, 69, 200, 216)
    for detail in ("100 m", "路段剩 1000 m  ·  110 km/h"):
      renderer._draw_tw_notice(hud, rl.Rectangle(30, 30, 1800, 1020), sign, ("固定測速", detail))
      box = self.gpu.draw_rectangle_rounded.call_args.args[0]
      self.assertGreater(box.y, sign.y + sign.height)
      self.assertLessEqual(box.x + box.width, 30 + 900 - 240)
      title, distance = hud._draw_text_centered.call_args_list[-2:]
      self.assertEqual(title.args[2], 58)
      self.assertLessEqual(self.measure(None, detail, distance.args[2]).x, box.width - 32)
      if detail == "100 m":
        self.assertEqual(distance.args[2], 50)


class TestView(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    # Load the actual display logic without constructing a 3X application or touching device Params.
    spec = importlib.util.spec_from_file_location(__package__+"._test_view", Path(__file__).with_name("view.py"))
    cls.view = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"openpilot.common.swaglog": NS(cloudlog=Mock()),
                                 "openpilot.system.ui.lib.text_measure": NS(measure_text_cached=Mock()),
                                 "openpilot.system.ui.lib.application": NS(gui_app=Mock(), font_fallback=Mock())}):
      spec.loader.exec_module(cls.view)

  def test_default_toggle_and_alerts(self):
    m = self.view.RoadMap()
    self.assertFalse(m.requested)
    for camera, alert in ((True, object()), (False, None)):
      m.hit = rl.Rectangle(10, 20, 100, 100)
      self.assertFalse(m.press((0, 0)))
      self.assertTrue(m.press((40, 50)))
      self.assertTrue(m.requested)
      self.assertFalse(m.can_offer(camera, alert))
      self.assertEqual(m.requested, camera)
      self.assertFalse(m.press((40, 50)))
      self.assertTrue(m.can_offer(True, None))
      self.assertEqual(m.requested, camera)
      m.reset()
      self.assertFalse(m.requested)

  def test_icon_hit_area_and_both_directions(self):
    for width in (1800, 2100):
      m = self.view.RoadMap()
      rect = rl.Rectangle(30, 30, width, 1020)
      with patch.object(self.view, "rl") as gpu:
        gpu.Rectangle, gpu.Vector2 = rl.Rectangle, rl.Vector2
        for requested in (False, True):
          m.button(rect)
          self.assertEqual(m.requested, requested)
          self.assertLess(m.hit.x + m.hit.width, rect.x + width - 224)
          self.assertFalse(m.press((m.hit.x + 2, m.hit.y + 2)))
          self.assertTrue(m.press((m.hit.x + 87, m.hit.y + 87)))
          self.assertNotEqual(m.requested, requested)
        self.assertEqual(gpu.draw_ring.call_count, 2)

  def test_return_after_alert_requires_current_fix_and_nearby_patch(self):
    m = self.view.RoadMap()
    sm = NS(alive={})
    rect = rl.Rectangle(30, 30, 2100, 1020)
    with patch.object(self.view, "fresh_fix") as fix, patch.object(self.view, "rl") as gpu, patch.object(self.view, "label"):
      self.assertFalse(m.can_offer(True, object()))
      self.assertTrue(m.can_offer(True, None))
      self.assertFalse(m.draw(rect, sm))  # previously on camera
      m.requested, m.texture = True, object()
      m.update_texture = Mock(return_value=((0., 0.), 0.))
      fix.return_value = (24., 121., 10., 20.)
      self.assertTrue(m.draw(rect, sm))
      for _ in range(3):
        self.assertFalse(m.can_offer(True, object()))
        self.assertIsNone(m.hit)
      gpu.unload_texture.assert_not_called()
      self.assertTrue(m.can_offer(True, None))
      fix.return_value = None
      self.assertFalse(m.draw(rect, sm))
      fix.return_value = (24., 121., 10., 75.)
      m.update_texture.return_value = ((400., 0.), 400.)
      self.assertFalse(m.draw(rect, sm))
      m.update_texture.return_value = ((0., 0.), 0.)
      self.assertTrue(m.draw(rect, sm))
      self.assertEqual(gpu.draw_texture_pro.call_count, 2)
      self.assertEqual(m.course, 75.)
      m.trip_changed(False)
      self.assertFalse(m.requested)

  def test_connected_camera_freeze_and_stream_switch(self):
    methods = ui_methods("augmented_road_view", "AugmentedRoadView", ["_camera_fresh"], None)
    cam = NS(frame=object(), client=NS(frame_id=10), stream_type=1, _frame_key=None)
    m = self.view.RoadMap()
    m.requested = True
    for i in range(30):
      self.assertTrue(m.can_offer(methods._camera_fresh(cam, 1+i/60), None))
    self.assertFalse(m.can_offer(methods._camera_fresh(cam, 1.5), None))
    self.assertFalse(m.requested)
    cam.client.frame_id += 1
    self.assertTrue(m.can_offer(methods._camera_fresh(cam, 1.6), None))
    self.assertFalse(m.requested)
    cam.stream_type = 2
    self.assertTrue(methods._camera_fresh(cam, 2.2))
    cam.frame = None
    self.assertFalse(methods._camera_fresh(cam, 2.3))

  def test_resume_forces_fresh_model_without_updated_flag(self):
    class SM(dict):
      recv_frame = {"extrinsicsCalibration": 2, "modelV2": 2}
      recv_time = {"modelV2": 9.95}
      valid = {"modelV2": True, "radarState": False}
      alive = {"modelV2": True}
      seen = {"carParams": False}
      updated = {"modelV2": False, "radarState": False, "carParams": False}
    sm = SM(extrinsicsCalibration=NS(height=[1.3]), modelV2=object())
    state = NS(received_since_started=lambda service: sm.recv_frame[service] > 1, sm=sm, has_longitudinal_control=False)
    methods = ui_methods("model_renderer", "ModelRenderer", ["suspend", "_render"], state)
    model = Mock(_suspended_at=None, _counter=1, _longitudinal_control=False, _transform_dirty=False,
                 _path=NS(raw_points=np.ones((3, 3))))
    rect = rl.Rectangle(30, 30, 2100, 1020)
    methods.suspend(model)
    methods._render(model, rect)  # same pre-map model
    sm.recv_frame["modelV2"] = 3
    methods.suspend(model)
    sm.recv_time["modelV2"] = 9.5
    methods._render(model, rect)  # newer but expired
    sm.recv_time["modelV2"] = 9.99
    sm.valid["modelV2"] = False
    methods._render(model, rect)
    model._draw_path.assert_not_called()
    model._draw_lane_lines.assert_not_called()
    sm.valid["modelV2"] = True
    methods._render(model, rect)
    model._update_raw_points.assert_called_once_with(sm["modelV2"])
    model._draw_path.assert_called_once_with()
    self.assertIsNone(model._suspended_at)

  def test_stale_gps_keeps_camera(self):
    gps = NS(hasFix=True, latitude=24., longitude=121., speed=0, horizontalAccuracy=5.,
             bearingDeg=0., bearingAccuracyDeg=0., source="ublox")
    class SM(dict):
      alive = valid = {"gpsLocationExternal": True, "gpsLocation": True}
      recv_time = {"gpsLocationExternal": 9., "gpsLocation": 11.}
    sm = SM(gpsLocationExternal=gps, gpsLocation=NS(**{**vars(gps), "latitude": 25.}))
    self.assertEqual(self.view.fresh_fix(sm, 12.)[0], 25.)
    m = self.view.RoadMap()
    m.requested = True
    with patch.object(self.view.time, "monotonic", return_value=13.):
      self.assertFalse(m.draw(None, sm))
    self.assertIn("GPS", m.status)
    self.assertIsNone(m.pool)

  def test_parking_file_and_preload_failure(self):
    with tempfile.TemporaryDirectory() as tmp, patch.object(parking, "HINT", Path(tmp) / "parking.json"):
      self.assertIsNone(parking.load_hint())
      parking.save_hint((24.100122, 120.555778))
      self.assertEqual(parking.load_hint(), (24.1, 120.556))
      self.assertEqual(parking.HINT.stat().st_mode & 0o777, 0o600)
      with patch.object(self.view, "build_patch", side_effect=OSError("no tiles")):
        self.assertIsNone(self.view.preload())
      for data in ("[]", "{}", "bad", "[0,0]", "[NaN, 120]", "[25,{}]"):
        parking.HINT.write_text(data)
        self.assertIsNone(parking.load_hint())

  def test_park_only_or_recent_stationary_shutdown(self):
    class SM(dict):
      alive = valid = {"carState": True}
      recv_time = {"carState": 12.}
    sm = SM(carState=NS(standstill=True, vEgo=0., gearShifter="drive"))
    m = self.view.RoadMap()
    m.pool = Mock()
    fix = (24.1, 120.556, 0., 0., 5., 0.)
    m.remember_stop(sm, fix, 12.)
    m.pool.submit.assert_not_called()
    with patch.object(self.view.time, "monotonic", return_value=12.3):
      m.trip_changed(False)
    m.pool.submit.assert_called_once_with(parking.save_hint, fix[:2])
    m.pool.submit.reset_mock()
    sm["carState"].gearShifter = "park"
    m.remember_stop(sm, None, 12.)
    m.remember_stop(sm, fix, 15.)  # stale car data
    m.pool.submit.assert_not_called()
    for _ in range(3):
      m.remember_stop(sm, fix, 12.)
    m.pool.submit.assert_called_once_with(parking.save_hint, fix[:2])
    sm["carState"].vEgo = 3.
    m.remember_stop(sm, fix, 12.)
    self.assertIsNone(m.stopped)

  def test_parked_tile_never_supplies_a_fix(self):
    class SM(dict):
      alive = valid = {}
    m = self.view.RoadMap()
    m.pool = Mock()
    m.pool.submit.return_value = Future()
    m.trip_changed(True)
    m.warm.set_result(((24., 121.), b"parked"))
    m.requested = True
    self.assertFalse(m.draw(None, SM()))
    self.assertIsNone(m.texture)
    self.assertIsNone(m.anchor)
    m.update_texture(25., 121., 350.)
    self.assertIsNone(m.texture)
    m.pool.submit.assert_called_with(self.view.build_patch, 25., 121., MPP)

  def test_preloaded_tile_reused_only_after_nearby_fix(self):
    m = self.view.RoadMap()
    m.warm = Future()
    m.warm.set_result(((24., 121.), bytes(SIZE*SIZE*3)))
    with patch.object(self.view, "rl") as gpu:
      gpu.load_texture_from_image.return_value = NS(id=1)
      _, distance = m.update_texture(24.0003, 121., 350.)
      self.assertEqual(gpu.update_texture.call_args.args[1].shape, (SIZE, SIZE, 3))
      gpu.set_texture_filter.assert_called_once_with(m.texture, gpu.TextureFilter.TEXTURE_FILTER_BILINEAR)
    self.assertLess(distance, 50)
    self.assertEqual(m.texture.id, 1)
    self.assertIsNone(m.pool)

  def test_cancelled_generation_and_failed_worker(self):
    m = self.view.RoadMap()
    done = Future()
    done.set_result(b"old trip")
    m.pending = (done, m.generation, (24., 121.), MPP)
    m.reset()
    m.pool = Mock()
    m.update_texture(25., 121., 350)
    self.assertIsNone(m.texture)
    m.pool.submit.assert_called_once_with(self.view.build_patch, 25., 121., MPP)
    failure = Future()
    failure.set_exception(ValueError("corrupt tile"))
    m.pending = (failure, m.generation, (25., 121.), MPP)
    with self.assertRaisesRegex(ValueError, "corrupt tile"):
      m.update_texture(25., 121., 350)
    m.fail()
    self.assertFalse(m.requested)
    self.assertGreater(m.error_until, 0)

  def test_speed_source_and_smooth_zoom(self):
    class SM(dict):
      alive = valid = {"carState": True}
      recv_time = {"carState": 10.}
    sm = SM(carState=NS(vEgo=110/3.6))
    m = self.view.RoadMap()
    m.requested, m.texture, m.mpp = True, object(), 5.25
    m.update_texture = Mock(return_value=((0., 0.), 0.))
    rect = rl.Rectangle(30, 30, 2100, 1020)
    with patch.object(self.view, "fresh_fix", return_value=(24., 121., 5., 45.)), patch.object(self.view, "rl"), \
         patch.object(self.view, "label"), patch.object(self.view.time, "monotonic") as clock:
      clock.return_value = 10.
      self.assertTrue(m.draw(rect, sm))
      self.assertAlmostEqual(m.ahead, 1200.)
      self.assertEqual(m.course, 45.)
      clock.return_value = 10.6  # carState gone stale; GPS is at 18 km/h
      self.assertTrue(m.draw(rect, sm))
      self.assertTrue(350 < m.ahead < 1200)
      for i in range(1, 75):
        prev = m.ahead
        clock.return_value = 10.6+i/10
        self.assertTrue(m.draw(rect, sm))
        self.assertTrue(350 <= m.ahead <= prev)
      self.assertAlmostEqual(m.ahead, 350, delta=.01)


if __name__ == "__main__":
  unittest.main()
