from unittest import TestCase

from opendbc.car.structs import car
from opendbc.car.volkswagen.values import CAR
from openpilot.sunnypilot.selfdrive.selfdrived.stock_acc_chime import AudibleAlert, CHIME_FRAMES, StockAccChime


class TestStockAccChime(TestCase):
  def setUp(self):
    self.cp = car.CarParams.new_message(carFingerprint=CAR.VOLKSWAGEN_SHARAN_MK2, pcmCruise=True)
    self.cs = car.CarState.new_message(canValid=True)
    self.chime = StockAccChime(self.cp)

  def sample(self, frame, enabled, initialized=True, native=AudibleAlert.none):
    self.cs.cruiseState.enabled = enabled
    self.chime.update(self.cs, initialized, frame)
    return self.chime.get_sound(native, frame)

  def test_edges_only(self):
    self.assertEqual(self.sample(0, False), AudibleAlert.none)
    self.assertEqual(self.sample(1, True), AudibleAlert.engage)
    self.assertEqual(self.sample(CHIME_FRAMES, True), AudibleAlert.engage)
    self.assertEqual(self.sample(CHIME_FRAMES + 1, True), AudibleAlert.none)
    self.assertEqual(self.sample(CHIME_FRAMES + 2, False), AudibleAlert.disengage)

  def test_native_wins_and_does_not_replay(self):
    self.sample(0, False)
    self.assertEqual(self.sample(1, True, native=AudibleAlert.warningImmediateUser), AudibleAlert.warningImmediateUser)
    self.assertEqual(self.sample(2, True), AudibleAlert.none)

  def test_reconnect(self):
    self.sample(0, False)
    self.sample(1, True)
    self.cs.canValid = False
    self.assertEqual(self.sample(2, False), AudibleAlert.none)
    self.cs.canValid = True
    self.assertEqual(self.sample(3, True), AudibleAlert.none)
    self.assertEqual(self.sample(4, False, False), AudibleAlert.none)
    self.assertEqual(self.sample(5, False), AudibleAlert.none)

  def test_excluded_configs(self):
    for field, value in (("passive", True), ("openpilotLongitudinalControl", True),
                         ("pcmCruise", False), ("carFingerprint", CAR.VOLKSWAGEN_PASSAT_NMS)):
      cp = self.cp.as_reader().as_builder()
      setattr(cp, field, value)
      self.chime = StockAccChime(cp)
      self.sample(0, False)
      self.assertEqual(self.sample(1, True), AudibleAlert.none)
