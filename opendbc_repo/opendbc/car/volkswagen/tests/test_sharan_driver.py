"""Offline Sharan CAN tests. No device, bus connection or parameters required."""
import math
import unittest
from collections import defaultdict
from types import SimpleNamespace

from opendbc.car import structs
from opendbc.car.volkswagen.carcontroller import CarController
from opendbc.car.volkswagen.interface import CarInterface
from opendbc.car.volkswagen.values import CAR, DBC, CarControllerParams


class TestSharanDriver(unittest.TestCase):
  def setUp(self):
    model = CAR.VOLKSWAGEN_SHARAN_MK2
    self.cp = CarInterface.get_non_essential_params(model)
    self.ctrl = CarController(DBC[model], self.cp, structs.CarParamsSP())
    self.cc_sp = structs.CarControlSP()
    self.cc = structs.CarControl.new_message(latActive=True)
    self.cc.actuators.torque = 0.4
    state = structs.CarState.new_message(canValid=True, vEgo=20 / 3.6)
    state.cruiseState.enabled = True
    self.cs = SimpleNamespace(out=state, gra_stock_values=defaultdict(int), ldw_stock_values={})

  def steer(self, driver, *, pressed=None):
    self.cs.out.steeringTorque = driver
    self.cs.out.steeringPressed = abs(driver) > 80 if pressed is None else pressed
    self.cs.gra_stock_values["COUNTER"] = (self.cs.gra_stock_values["COUNTER"] + 1) % 16
    out, msgs = self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, 0)
    self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, 0)
    # Check the packed HCA_1 torque, direction and request bit against feedback.
    data = next(data for addr, data, _ in msgs if addr == 0xD2)
    torque = ((data[2] | ((data[3] & 0x7f) << 8)) // 32) * (-1 if data[3] & 0x80 else 1)
    self.assertEqual(torque, out.torqueOutputCan)
    self.assertEqual(data[1] >> 4, 7 if torque else 3)
    self.buttons = [data for addr, data, _ in msgs if addr == 0x38A]
    return torque

  def test_no_automatic_speed_or_blinker_reduction(self):
    self.cs.out.leftBlinker = True
    self.cs.out.steeringAngleDeg = 90
    self.cs.out.steeringRateDeg = 175
    for speed in (6.1, 10, 12.6, 15, 20, 25, 30, 35, 54):
      self.cs.out.vEgo = speed / 3.6
      for _ in range(25):
        torque = self.steer(80)
      self.assertEqual(torque, 119)
      self.assertEqual(self.ctrl.driver_scale, 1)
      self.assertFalse(self.buttons)

  def test_driver_only_both_directions_and_speed_boundary(self):
    self.cs.out.vEgo = 30.01 / 3.6
    self.steer(130)
    self.assertEqual(self.ctrl.driver_scale, 1)
    self.cs.out.vEgo = 30 / 3.6
    self.steer(130, pressed=False)
    self.assertEqual(self.ctrl.driver_scale, 1)
    for direction in (-1, 1):
      self.cc.actuators.torque = 0.4 * direction
      for driver in (-130, 130):
        for _ in range(40):
          torque = self.steer(driver)
        self.assertEqual(torque, direction * 75)
        self.assertFalse(self.buttons)
        self.assertAlmostEqual(self.ctrl.driver_scale, 0.625)

  def test_sharan_cap_and_rate_limits_in_both_directions(self):
    for direction in (-1, 1):
      self.cc.actuators.torque = direction
      last = 0
      for _ in range(70):
        output = self.steer(0)
        self.assertLessEqual(abs(output), 298)
        self.assertLessEqual(abs(output - last), 6)
        last = output
      self.assertEqual(last, direction * 298)
      self.cc.latActive = False
      self.assertEqual(self.steer(0), 0)
      self.cc.latActive = True

  def test_recovery_and_rate_limits(self):
    self.cc.actuators.torque = 1.0
    for _ in range(50):
      last = self.steer(0)
    self.assertEqual(last, 298)
    for _ in range(30):
      torque = self.steer(180)
      self.assertLessEqual(abs(torque - last), 10)
      self.assertFalse(self.buttons)
      last = torque
    self.assertEqual(self.ctrl.driver_scale, 0.25)
    self.assertEqual(last, 74)
    self.cs.out.vEgo = 31 / 3.6
    for i in range(1, 51):
      torque = self.steer(0)
      self.assertAlmostEqual(self.ctrl.driver_scale, 0.25 + i * 0.015)
      self.assertTrue(0 <= torque - last <= 6)
      last = torque
    self.assertEqual(last, 298)

  def test_crossing_speed_boundary_while_still_pressing(self):
    self.cs.out.vEgo = 30 / 3.6
    self.steer(130)
    self.assertAlmostEqual(self.ctrl.driver_scale, 0.625)
    self.cs.out.vEgo = 30.01 / 3.6
    self.steer(130)
    self.assertAlmostEqual(self.ctrl.driver_scale, 0.64)
    for _ in range(30):
      self.steer(130)
    self.assertEqual(self.ctrl.driver_scale, 1)

  def test_stock_cancel_has_priority_even_above_30(self):
    self.cs.out.vEgo = 60 / 3.6
    self.assertEqual(self.steer(-181), 0)
    self.assertTrue(self.ctrl.driver_torque_safety_active)
    self.assertTrue(self.buttons[0][1] & 2)
    self.cc.cruiseControl.resume = True
    self.assertEqual(self.steer(-100), 0)
    self.assertTrue(self.ctrl.driver_torque_safety_active)
    self.assertEqual(self.steer(-99), 0)
    self.assertFalse(self.ctrl.driver_torque_safety_active)
    self.assertTrue(self.ctrl.stock_acc_cancel_pending)
    self.cs.out.cruiseState.enabled = False
    self.steer(0)
    self.assertTrue(self.ctrl.driver_resume_inhibited)
    self.assertFalse(self.buttons)
    self.cc.cruiseControl.resume = False
    self.steer(0)
    self.assertFalse(self.ctrl.driver_resume_inhibited)

  def test_invalid_cruise_off_is_not_a_cancel_acknowledgement(self):
    self.steer(0)
    # GRA hasn't advanced yet; a missing CAN frame looks like ACC off.
    self.cs.out.steeringTorque = 181
    self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, 0)
    self.cs.out.canValid = self.cs.out.cruiseState.enabled = False
    self.cs.out.steeringTorque = 0
    self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, 0)
    self.cs.out.canValid = self.cs.out.cruiseState.enabled = True
    self.assertEqual(self.steer(0), 0)
    self.assertTrue(self.buttons[0][1] & 2)
    self.assertTrue(self.ctrl.stock_acc_cancel_pending)
    self.cs.out.cruiseState.enabled = False
    self.steer(0)
    self.assertFalse(self.ctrl.stock_acc_cancel_pending)

  def test_intervention_cancels_icbm_burst_on_intermediate_frame(self):
    button = structs.IntelligentCruiseButtonManagement.SendButtonState
    icbm = self.cc_sp.intelligentCruiseButtonManagement
    icbm.sendButton = button.increase
    self.ctrl.frame = 30

    def buttons(driver, counter):
      self.cs.out.steeringTorque = driver
      self.cs.gra_stock_values["COUNTER"] = counter
      _, msgs = self.ctrl.update(self.cc.as_reader(), self.cc_sp, self.cs, self.ctrl.frame * 10_000_000)
      return [(data[1] & 0x3e, data[2] & 3) for addr, data, _ in msgs if addr == 0x38A]

    self.assertEqual(buttons(0, 0), [(8, 0)])
    self.assertGreater(self.ctrl.frames_left, 0)
    self.assertEqual(buttons(181, 0), [])  # no fresh GRA counter, and between HCA frames
    self.assertEqual(self.ctrl.frames_left, 0)
    self.cc.cruiseControl.resume = True
    self.assertEqual(buttons(0, 1), [(2, 0)])  # Cancel, with no Resume or speed request
    self.assertEqual(self.ctrl.apply_torque_last, 0)
    self.cs.out.cruiseState.enabled = False
    self.cc.cruiseControl.resume = False
    for i in range(30):
      self.assertEqual(buttons(0, i % 16), [])
    icbm.sendButton = button.none
    self.assertEqual(buttons(0, 14), [])
    self.cs.out.cruiseState.enabled = True
    icbm.sendButton = button.decrease
    self.assertEqual(buttons(0, 15), [(4, 0)])

  def test_no_stock_cancel_link_when_longitudinal_is_not_stock(self):
    self.cp.openpilotLongitudinalControl = True
    self.cp.pcmCruise = False
    self.assertFalse(CarControllerParams(self.cp).SHARAN_DRIVER_TORQUE_GUARD_ENABLED)

  def test_inactive_resets_and_never_requests_steering(self):
    self.steer(150)
    self.assertLess(self.ctrl.driver_scale, 1)
    self.cc.latActive = False
    self.assertEqual(self.steer(140), 0)
    self.assertEqual(self.ctrl.driver_scale, 1)
    self.assertFalse(self.buttons)

  def test_invalid_can_and_nonfinite_driver_latch(self):
    self.cs.out.canValid = False
    self.assertEqual(self.steer(0), 0)
    self.assertTrue(self.ctrl.driver_torque_safety_active)
    self.cs.out.canValid = True
    for invalid in (math.nan, math.inf, -math.inf):
      self.assertEqual(self.steer(invalid), 0)
      self.assertTrue(self.ctrl.driver_torque_safety_active)
      self.assertTrue(self.buttons[0][1] & 2)

  def test_scope_and_limits(self):
    self.assertAlmostEqual(self.cp.minSteerSpeed * 3.6, 6, places=5)
    self.assertEqual(self.ctrl.CCP.STEER_MAX, 298)
    self.assertAlmostEqual(self.cp.maxLateralAccel, 2.5)
    self.assertAlmostEqual(self.cp.lateralTuning.torque.latAccelFactor, 1.7)
    self.assertAlmostEqual(self.cp.lateralTuning.torque.friction, 0.1)
    for model in (CAR.VOLKSWAGEN_GOLF_MK7, CAR.VOLKSWAGEN_PASSAT_NMS):
      params = CarControllerParams(CarInterface.get_non_essential_params(model))
      self.assertFalse(params.SHARAN_DRIVER_YIELD_ENABLED)
      self.assertFalse(params.SHARAN_DRIVER_TORQUE_GUARD_ENABLED)
      self.assertEqual(params.STEER_MAX, 300)
