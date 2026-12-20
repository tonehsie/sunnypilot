import ast
import importlib.util
import io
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
import pyray as rl
from PIL import Image

from .geometry import MAX_DRIFT, METRES, MPP, SIZE, forward_range, patch_level, screen_delta, tile_path, viewport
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
    im = Image.open(io.BytesIO(data))
    self.assertEqual(im.size, (SIZE, SIZE))
    self.assertEqual(im.getpixel((512, 512)), paint.CAMERA)
    self.assertIn(paint.SIGN, {color for _, color in im.crop((496, 496, 528, 528)).getcolors()})
    self.assertEqual(im.getpixel((512, 512-round(.002*METRES/2))), paint.SIGN)
    self.assertEqual(im.getpixel((512, 512+round(.002*METRES/2))), paint.SECTION)
    dx = round(.001*METRES*math.cos(math.radians(lat))/2)
    for x in (512-dx, 512+dx):
      self.assertNotEqual(im.getpixel((x, 512)), paint.BG)
    decoded = rl.load_image_from_memory(".png", data, len(data))  # CPU decode: no window / GPU needed
    try:
      self.assertEqual((decoded.width, decoded.height), im.size)
    finally:
      rl.unload_image(decoded)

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

  def test_wider_patch_includes_distant_camera_and_map_only_end(self):
    lat, lon = 24.1, 120.8
    self.tile(96, 483, lat, lon)
    self.points.write_text(json.dumps([[lat + 1200/METRES, lon, "mobile"]]))
    self.points.with_name("section_ends.json").write_text(json.dumps([[lat - 800/METRES, lon]]))
    mpp = patch_level(1200, MPP)
    im = Image.open(io.BytesIO(paint.render(self.root, self.points, lat, lon, mpp)))
    self.assertEqual(im.getpixel((512, 512-round(1200/mpp))), paint.CAMERA)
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


def ui_methods(module, name, methods, state):
  # Run the actual UI methods without importing the device's native EGL or IPC libraries.
  source = Path(__file__).resolve().parents[2] / "selfdrive" / "ui" / "onroad" / (module+".py")
  tree = ast.parse(source.read_text())
  cls = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == name)
  code = [item for item in cls.body if isinstance(item, ast.FunctionDef) and item.name in methods]
  constants = [item for item in tree.body if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant)]
  ctx = dict(rl=rl, ui_state=state, time=NS(monotonic=lambda: 10.))
  exec(compile(ast.Module(constants + code, []), str(source), "exec"), ctx)
  return NS(**{key: ctx[key] for key in methods})


class TestView(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    # Load the actual display logic without constructing a 3X application or touching device Params.
    spec = importlib.util.spec_from_file_location(__package__+"._test_view", Path(__file__).with_name("view.py"))
    cls.view = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"openpilot.common.swaglog": NS(cloudlog=Mock()),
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
      self.assertFalse(m.requested)
      self.assertFalse(m.press((40, 50)))
      self.assertTrue(m.can_offer(True, None))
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
      recv_frame = {"liveCalibration": 2, "modelV2": 2}
      recv_time = {"modelV2": 9.95}
      valid = {"modelV2": True, "radarState": False}
      alive = {"modelV2": True}
      seen = {"carParams": False}
      updated = {"modelV2": False, "radarState": False, "carParams": False}
    sm = SM(selfdriveState=NS(experimentalMode=False), liveCalibration=NS(height=[1.3]), modelV2=object())
    methods = ui_methods("model_renderer", "ModelRenderer", ["suspend", "_render"], NS(started_frame=1, sm=sm))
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
    model._draw_path.assert_called_once_with(sm)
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
    m.warm.set_result(((24., 121.), b"parked"))
    with patch.object(self.view, "rl") as gpu:
      gpu.load_image_from_memory.return_value = NS(width=SIZE, height=SIZE)
      gpu.load_texture_from_image.return_value = NS(id=1)
      _, distance = m.update_texture(24.0003, 121., 350.)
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
