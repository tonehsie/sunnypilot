"""Offline VW-PQ tests. Exercise production packing; never connect to a vehicle."""
import math
import unittest
from collections import defaultdict
from types import SimpleNamespace

from opendbc.car import structs
from opendbc.car.volkswagen.carcontroller import CarController
from opendbc.car.volkswagen.interface import CarInterface
from opendbc.car.volkswagen.values import CAR, DBC


class TestSharanReturn(unittest.TestCase):
  def setUp(self):
    model = CAR.VOLKSWAGEN_SHARAN_MK2
    cp = CarInterface.get_non_essential_params(model)
    self.ctrl = CarController(DBC[model], cp, structs.CarParamsSP())
    self.cc_sp = structs.CarControlSP()
    self.cc = structs.CarControl.new_message(latActive=True)
    self.state = structs.CarState.new_message(canValid=True, vEgo=20 / 3.6)
    self.cs = SimpleNamespace(out=self.state, gra_stock_values=defaultdict(int), ldw_stock_values={})

  def request(self, ms, driver=0, angle=60, rate=-40, torque=-100):
    self.state.steeringAngleDeg = angle
    self.state.steeringRateDeg = rate
    self.state.steeringTorque = driver
    self.state.steeringPressed = abs(driver) > self.ctrl.CCP.STEER_DRIVER_ALLOWANCE
    return self.ctrl._sharan_return_torque(self.state, torque, ms * 1_000_000)

  def test_manual_turn_and_release_both_sides(self):
    for s in (-1, 1):
      self.assertEqual(self.request(0, 130*s, 60*s, 45*s, -100*s), -100*s)
      self.assertEqual(self.request(100, 0, 60*s, -40*s, -100*s), -80*s)
      self.assertEqual(self.request(1500, 0, 45*s, -40*s, -100*s), -80*s)
      self.assertEqual(self.request(1750, 0, 40*s, -40*s, -100*s), -90*s)
      self.assertEqual(self.request(2000, 0, 35*s, -40*s, -100*s), -100*s)

  def test_no_trigger_on_blinker_angle_light_input_or_countersteering(self):
    self.state.leftBlinker = True
    for driver, angle in ((0, 85), (80, 60), (120, 29), (-130, 70)):
      self.request(0, driver, angle)
      self.assertEqual(self.request(200), -100)

  def test_only_inward_and_fades_near_center(self):
    self.request(0, 120)
    self.assertEqual(self.request(20, torque=100), 100)
    self.assertEqual(self.request(40, torque=0), 0)
    self.assertEqual(self.request(60, rate=50), -100)
    self.assertEqual(self.request(80, rate=0), -100)
    self.assertEqual(self.request(100, rate=-10), -90)
    self.assertEqual(self.request(120, angle=20), -90)
    self.assertEqual(self.request(140, angle=10), -100)
    self.assertEqual(self.request(160, angle=-55, rate=40, torque=100), 100)
    self.assertEqual(self.request(180), -100)

  def test_small_requests_keep_sign_and_never_lose_more_than_one_fifth(self):
    self.request(0, 130)
    for n in range(self.ctrl.CCP.STEER_MAX + 1):
      result = self.request(100, torque=-n)
      self.assertEqual(result, -(n - n // 5))

  def test_regrab_and_clock_rollback(self):
    self.request(1000, 130)
    self.assertEqual(self.request(1200), -80)
    self.assertEqual(self.request(1220, -100), -100)
    self.assertEqual(self.request(1240), -100)
    self.request(1500, 130)
    self.assertEqual(self.request(1400), -100)
    self.assertEqual(self.request(1600), -100)

  def test_speed_and_invalid_state_clear_the_window(self):
    self.state.vEgo = 30 / 3.6
    for attr, value in (("vEgo", 30.1 / 3.6), ("vEgo", 5 / 3.6), ("vEgo", math.nan),
                        ("standstill", True), ("canValid", False), ("steerFaultPermanent", True), ("steerFaultTemporary", True)):
      self.request(0, 130)
      self.assertEqual(self.request(50), -80)
      previous = getattr(self.state, attr)
      setattr(self.state, attr, value)
      self.assertEqual(self.request(100), -100)
      setattr(self.state, attr, previous)
      self.assertEqual(self.request(120), -100)
    for angle, rate in ((math.inf, -40), (math.nan, -40), (60, math.nan), (60, -math.inf)):
      self.request(0, 130)
      self.assertEqual(self.request(100, angle=angle, rate=rate), -100)
      self.assertEqual(self.request(120), -100)

  def step(self, driver, request=-0.4, angle=60, rate=-40):
    self.state.steeringAngleDeg = angle
    self.state.steeringRateDeg = rate
    self.state.steeringTorque = driver
    self.state.steeringPressed = abs(driver) > self.ctrl.CCP.STEER_DRIVER_ALLOWANCE
    self.cc.actuators.torque = request
    self.cs.gra_stock_values["COUNTER"] = (self.cs.gra_stock_values["COUNTER"] + 1) % 16
    t = self.ctrl.frame * 10_000_000
    fb, msgs = self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, t)
    self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, t + 10_000_000)
    data = next(data for addr, data, _ in msgs if addr == 0xd2)
    actual = ((data[2] | ((data[3] & 127) << 8)) // 32) * (-1 if data[3] & 128 else 1)
    self.assertEqual(actual, fb.torqueOutputCan)
    self.assertEqual(data[1] >> 4, 7 if actual else 3)
    self.cancel = any(data[1] & 2 for addr, data, _ in msgs if addr == 0x38a)
    return actual

  def test_packed_torque_on_release_and_disengagement(self):
    nominal = round(self.ctrl.CCP.STEER_MAX * 0.4)
    for s in (-1, 1):
      self.cc.latActive = False
      self.assertEqual(self.step(0), 0)
      self.cc.latActive = True
      last = self.step(130*s, 0., 60*s, 45*s)
      self.assertEqual(last, 0)
      for _ in range(50):
        actual = self.step(0, -0.4*s, 60*s, -40*s)
        self.assertLessEqual(abs(actual-last), self.ctrl.CCP.STEER_DELTA_UP)
        self.assertFalse(self.cancel)
        last = actual
      self.assertEqual(last, -s * (nominal - int(nominal * .2)))
      self.cc.latActive = False
      self.assertEqual(self.step(0), 0)
      self.cc.latActive = True
      for _ in range(30):
        restored = self.step(0, -0.4*s, 60*s, -40*s)
      self.assertEqual(restored, -s * nominal)

  def test_intervention_has_priority_and_old_window_is_not_reused(self):
    self.state.cruiseState.enabled = True
    self.step(130)
    self.step(0)
    self.assertEqual(self.step(181), 0)
    self.assertTrue(self.cancel)
    self.assertEqual(self.step(100), 0)
    self.assertTrue(self.ctrl.driver_torque_safety_active)
    self.assertEqual(self.step(99), 0)
    self.assertTrue(self.ctrl.stock_acc_cancel_pending)
    self.state.cruiseState.enabled = False
    for _ in range(30):
      resumed = self.step(0)
    self.assertEqual(resumed, -round(self.ctrl.CCP.STEER_MAX * .4))

  def test_other_pq_car_does_not_use_return_assist(self):
    model = CAR.VOLKSWAGEN_PASSAT_NMS
    cp = CarInterface.get_non_essential_params(model)
    self.ctrl = CarController(DBC[model], cp, structs.CarParamsSP())
    self.step(130)
    for _ in range(50):
      requested = self.step(0)
    self.assertEqual(requested, -round(self.ctrl.CCP.STEER_MAX * .4))
