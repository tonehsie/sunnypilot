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
import pyray as rl
from PIL import Image

from .geometry import METRES, SIZE, screen_delta, tile_path
from . import paint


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

  def test_cancelled_generation_and_failed_worker(self):
    m = self.view.RoadMap()
    done = Future()
    done.set_result(b"old trip")
    m.pending = (done, m.generation, (24., 121.))
    m.reset()
    m.pool = Mock()
    m.update_texture(25., 121.)
    self.assertIsNone(m.texture)
    m.pool.submit.assert_called_once_with(self.view.build_patch, 25., 121.)
    failure = Future()
    failure.set_exception(ValueError("corrupt tile"))
    m.pending = (failure, m.generation, (25., 121.))
    with self.assertRaisesRegex(ValueError, "corrupt tile"):
      m.update_texture(25., 121.)
    m.fail()
    self.assertFalse(m.requested)
    self.assertGreater(m.error_until, 0)


if __name__ == "__main__":
  unittest.main()
