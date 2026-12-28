import math
import numpy as np
from opendbc.can import CANPacker
from opendbc.car import Bus, DT_CTRL, structs
from opendbc.car.lateral import apply_driver_steer_torque_limits
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.interfaces import CarControllerBase
from opendbc.car.volkswagen import mebcan, mlbcan, mqbcan, pqcan
from opendbc.car.volkswagen.values import CanBus, CarControllerParams, VolkswagenFlags
from opendbc.sunnypilot.car.volkswagen.icbm import IntelligentCruiseButtonManagementInterface

VisualAlert = structs.CarControl.HUDControl.VisualAlert
LongCtrlState = structs.CarControl.Actuators.LongControlState
SendButtonState = structs.IntelligentCruiseButtonManagement.SendButtonState


class HCAMitigation:
  """
  Manages HCA fault mitigations for VW/Audi EPS racks:
    * Reduces torque by 1 for a single frame after commanding the same torque value for too long
  """

  def __init__(self, CCP):
    self._max_same_torque_frames = CCP.STEER_TIME_STUCK_TORQUE / (DT_CTRL * CCP.STEER_STEP)
    self._same_torque_frames = 0

  def update(self, apply_torque, apply_torque_last):
    if apply_torque != 0 and apply_torque_last == apply_torque:
      self._same_torque_frames += 1
      if self._same_torque_frames > self._max_same_torque_frames:
        apply_torque -= (1, -1)[apply_torque < 0]
        self._same_torque_frames = 0
    else:
      self._same_torque_frames = 0

    return apply_torque


class CarController(CarControllerBase, IntelligentCruiseButtonManagementInterface):
  SHARAN_RETURN_WINDOW_S = 2.0
  SHARAN_RETURN_FADE_S = 0.5
  SHARAN_RETURN_MAX_REDUCTION = 0.20

  def __init__(self, dbc_names, CP, CP_SP):
    super().__init__(dbc_names, CP, CP_SP)
    IntelligentCruiseButtonManagementInterface.__init__(self, CP, CP_SP)
    self.CCP = CarControllerParams(CP)
    self.CAN = CanBus(CP)
    self.packer_pt = CANPacker(dbc_names[Bus.pt])
    self.aeb_available = not CP.flags & VolkswagenFlags.PQ

    if CP.flags & VolkswagenFlags.MEB:
      self.meb_long_state = mebcan.MebLongStateMachine(self.CP, self.CCP)

    if CP.flags & VolkswagenFlags.PQ:
      self.CCS = pqcan
    elif CP.flags & VolkswagenFlags.MLB:
      self.CCS = mlbcan
    else:
      self.CCS = mqbcan

    self.apply_torque_last = 0
    self.apply_curvature_last = 0.
    self.steering_power_last = 0
    self.accel_last = 0.
    self.lead_distance_bars_last = None
    self.distance_bar_frame = 0
    self.gra_acc_counter_last = None
    self.hca_mitigation = HCAMitigation(self.CCP)
    self._turn_side = 0
    self._last_turn_ns = 0
    self.driver_scale = 1.0
    self.driver_torque_safety_active = False
    self.stock_acc_cancel_pending = False
    self.driver_resume_inhibited = False

  def _sharan_intervention(self, state, CC, CC_SP):
    # A lost driver measurement must not release an intervention. Keep the
    # cancellation pending through intervening frames until ACC reports off.
    effort = abs(state.steeringTorque)
    if not state.canValid or not math.isfinite(effort) or effort > self.CCP.SHARAN_DRIVER_TORQUE_TRIGGER:
      self.driver_torque_safety_active = True
    elif effort < self.CCP.SHARAN_DRIVER_TORQUE_RELEASE:
      self.driver_torque_safety_active = False

    if state.canValid and not state.cruiseState.enabled:
      self.stock_acc_cancel_pending = False
    elif state.cruiseState.enabled and self.driver_torque_safety_active:
      self.stock_acc_cancel_pending = True

    inhibited = self.driver_torque_safety_active or self.stock_acc_cancel_pending
    if inhibited:
      self.driver_resume_inhibited = True
    elif not CC.cruiseControl.resume and CC_SP.intelligentCruiseButtonManagement.sendButton == SendButtonState.none:
      self.driver_resume_inhibited = False
    return inhibited

  def _sharan_driver_scale(self, state):
    # Only measured driver input can initiate reduction. The same rule applies to
    # left and right turns; a blinker or steering angle alone is not an override.
    p = self.CCP
    target = 1.0
    if 0.0 <= state.vEgo <= p.SHARAN_YIELD_MAX_SPEED and state.steeringPressed:
      span = p.SHARAN_DRIVER_TORQUE_TRIGGER - p.STEER_DRIVER_ALLOWANCE
      effort = min(1.0, max(0.0, (abs(state.steeringTorque) - p.STEER_DRIVER_ALLOWANCE) / span))
      target -= effort * (1.0 - p.SHARAN_YIELD_MIN_SCALE)

    # Release gradually even if speed crosses 30 km/h or pressure flickers.
    # The VW rate and opposing-torque limits are still applied last.
    step = (1.0 - p.SHARAN_YIELD_MIN_SCALE) * DT_CTRL * p.STEER_STEP / p.SHARAN_YIELD_RECOVERY_S
    return min(target, self.driver_scale + step)

  def _sharan_return_torque(self, state, requested: int, now_nanos: int) -> int:
    """Soften only assist in the direction of an already unwinding manual turn."""
    angle, rate = state.steeringAngleDeg, state.steeringRateDeg
    if (not state.canValid or state.standstill or not self.CP.minSteerSpeed < state.vEgo <= self.CCP.SHARAN_YIELD_MAX_SPEED
        or not math.isfinite(angle) or not math.isfinite(rate) or state.steerFaultTemporary or state.steerFaultPermanent):
      self._turn_side = 0
      return requested

    if state.steeringPressed:
      # Arm only on a real turn into this side, never on a blinker, wheel angle alone or countersteering.
      self._turn_side = 0
      if abs(angle) >= 30 and angle * state.steeringTorque > 0 and abs(state.steeringTorque) > self.CCP.STEER_DRIVER_ALLOWANCE:
        self._turn_side = 1 if angle > 0 else -1
        self._last_turn_ns = now_nanos
      return requested

    side = self._turn_side
    if not side:
      return requested
    age = (now_nanos - self._last_turn_ns) * 1e-9
    if not 0 <= age < self.SHARAN_RETURN_WINDOW_S or side * angle <= 10:
      self._turn_side = 0
      return requested
    if side * requested >= 0 or side * rate >= 0:
      return requested

    # Fade out in the last 0.5 s and near center. Fade in with the actual return
    # rate, without holding or generating a steering command.
    time_weight = (self.SHARAN_RETURN_WINDOW_S - age) / self.SHARAN_RETURN_FADE_S
    weight = min(1.0, time_weight, (side * angle - 10) / 20, -side * rate / 20)
    # Round the reduction down, so even small integer requests stay within the bound.
    return requested + side * int(abs(requested) * self.SHARAN_RETURN_MAX_REDUCTION * weight)

  def update(self, CC, CC_SP, CS, now_nanos):
    actuators = CC.actuators
    hud_control = CC.hudControl
    can_sends = []

    # **** Steering Controls ************************************************ #

    inhibited = self.CCP.SHARAN_DRIVER_TORQUE_GUARD_ENABLED and self._sharan_intervention(CS.out, CC, CC_SP)
    if self.frame % self.CCP.STEER_STEP == 0:
      apply_torque = 0
      if self.CP.flags & VolkswagenFlags.MEB:
        # Logic to avoid HCA refused state:
        #   * steering power as counter and near zero before OP lane assist deactivation
        # MEB rack can be used continuously without time limits
        # maximum real steering angle change ~ 120-130 deg/s

        if CC.latActive:
          hca_enabled = True
          # compensate the gap between measured and current curvature
          apply_curvature = actuators.curvature + (CS.curvature_meas - CC.currentCurvature)
          apply_curvature = self.CCP.CURVATURE_LIMITS.apply_limits(apply_curvature, self.apply_curvature_last, CS.out.vEgoRaw, CS.curvature_meas,
                                                                   CC.latActive, self.CCP.STEER_STEP)

          min_power = max(self.steering_power_last - self.CCP.STEERING_POWER_STEP, self.CCP.STEERING_POWER_MIN)
          max_power = min(self.steering_power_last + self.CCP.STEERING_POWER_STEP, self.CCP.STEERING_POWER_MAX)
          target_power_driver = int(np.interp(abs(CS.out.steeringTorque), [self.CCP.STEER_DRIVER_ALLOWANCE, self.CCP.STEER_DRIVER_MAX],
                                                                          [self.CCP.STEERING_POWER_MAX, self.CCP.STEERING_POWER_MIN]))
          target_power = int(np.interp(CS.out.vEgo, [0., 0.5], [self.CCP.STEERING_POWER_MIN, target_power_driver]))
          steering_power = min(max(target_power, min_power), max_power)

        else:
          if self.steering_power_last > 0:  # keep HCA alive until steering power has reduced to zero
            hca_enabled = True
            apply_curvature = float(np.clip(CS.curvature_meas, -self.CCP.CURVATURE_MAX, self.CCP.CURVATURE_MAX))
            steering_power = max(self.steering_power_last - self.CCP.STEERING_POWER_STEP, 0)
          else:
            hca_enabled = False
            apply_curvature = 0.  # inactive curvature
            steering_power = 0

        can_sends.append(mebcan.create_steering_control(self.packer_pt, self.CAN.pt, apply_curvature, hca_enabled, steering_power))
        self.apply_curvature_last = apply_curvature
        self.steering_power_last = steering_power

      else:
        if CC.latActive and not inhibited:
          if self.CCP.SHARAN_DRIVER_YIELD_ENABLED:
            self.driver_scale = self._sharan_driver_scale(CS.out)
          new_torque = int(round(actuators.torque * self.CCP.STEER_MAX * self.driver_scale))
          if self.CCP.SHARAN_DRIVER_TORQUE_GUARD_ENABLED:
            new_torque = self._sharan_return_torque(CS.out, new_torque, now_nanos)
          apply_torque = apply_driver_steer_torque_limits(new_torque, self.apply_torque_last, CS.out.steeringTorque, self.CCP)
        else:
          self._turn_side = 0
          self.driver_scale = 1.0

        apply_torque = self.hca_mitigation.update(apply_torque, self.apply_torque_last)
        hca_enabled = apply_torque != 0
        self.apply_torque_last = apply_torque
        can_sends.append(self.CCS.create_steering_control(self.packer_pt, self.CAN.pt, apply_torque, hca_enabled))

      if self.CP.flags & VolkswagenFlags.STOCK_HCA_PRESENT:
        # Pacify VW Emergency Assist driver inactivity detection by changing its view of driver steering input torque
        # to the greatest of actual driver input or 2x openpilot's output (1x openpilot output is not enough to
        # consistently reset inactivity detection on straight level roads). See commaai/openpilot#23274 for background.
        ea_simulated_torque = float(np.clip(apply_torque * 2, -self.CCP.STEER_MAX, self.CCP.STEER_MAX))
        if abs(CS.out.steeringTorque) > abs(ea_simulated_torque):
          ea_simulated_torque = CS.out.steeringTorque
        can_sends.append(mqbcan.create_eps_update(self.packer_pt, self.CAN.cam, CS.eps_stock_values, ea_simulated_torque))

    # Emergency Assist intervention
    if self.CP.flags & VolkswagenFlags.MEB and self.CP.flags & VolkswagenFlags.STOCK_KLR_PRESENT:
      # send capacitive steering wheel hands-on message to keep ACC resume active and control Emergency Assist
      # MEB Emergency Assist brake jerks after 30s of continued hands-off time.
      # We send the stock wheeltouch message to start the stock DM timer when openpilot latches the critical driver monitoring alert
      if self.frame % self.CCP.KLR_01_STEP == 0:
        lat_active = CC.latActive and not CC.driverMonitoringEscalation
        can_sends.append(mebcan.create_capacitive_wheel_touch(self.packer_pt, self.CAN.cam, lat_active, CS.klr_stock_values))
        can_sends.append(mebcan.create_capacitive_wheel_touch(self.packer_pt, self.CAN.pt, lat_active, CS.klr_stock_values))

    # **** Acceleration Controls ******************************************** #

    if self.CP.openpilotLongitudinalControl:
      if self.frame % self.CCP.ACC_CONTROL_STEP == 0:
        if self.CP.flags & VolkswagenFlags.MEB:
          accel = float(np.clip(actuators.accel, self.CCP.ACCEL_MIN, self.CCP.ACCEL_MAX))
          accel, acc_status, acc_hold_type, braking_to_stop, leaving_standstill = self.meb_long_state.update(CS, CC, accel)
          can_sends.extend(mebcan.create_acc_accel_control(self.packer_pt, self.CAN.pt, self.CCP, CS.acc_type, CC.enabled,
                                                           accel, acc_status, acc_hold_type, braking_to_stop, leaving_standstill,
                                                           CS.out.vEgoRaw * CV.MS_TO_KPH, CS.travel_assist_available))

        else:
          stopping = actuators.longControlState == LongCtrlState.stopping
          acc_control = self.CCS.acc_control_value(CS.out.cruiseState.available, CS.out.accFaulted, CC.longActive)
          accel = float(np.clip(actuators.accel, self.CCP.ACCEL_MIN, self.CCP.ACCEL_MAX) if CC.longActive else 0)
          starting = actuators.longControlState == LongCtrlState.pid and (CS.esp_hold_confirmation or CS.out.vEgo < 0.25)
          can_sends.extend(self.CCS.create_acc_accel_control(self.packer_pt, self.CAN.pt, CS.acc_type, CC.longActive, accel,
                                                             acc_control, stopping, starting, CS.esp_hold_confirmation))

        self.accel_last = accel

      #if self.aeb_available:
      #  if self.frame % self.CCP.AEB_CONTROL_STEP == 0:
      #    can_sends.append(self.CCS.create_aeb_control(self.packer_pt, False, False, 0.0))
      #  if self.frame % self.CCP.AEB_HUD_STEP == 0:
      #    can_sends.append(self.CCS.create_aeb_hud(self.packer_pt, False, False))

    # **** HUD Controls ***************************************************** #

    if self.frame % self.CCP.LDW_STEP == 0:
      hud_alert = 0
      if hud_control.visualAlert in (VisualAlert.steerRequired, VisualAlert.ldw) or (CC.latActive and inhibited):
        hud_alert = self.CCP.LDW_MESSAGES["laneAssistTakeOver"]
      can_sends.append(self.CCS.create_lka_hud_control(self.packer_pt, self.CAN.pt, CS.ldw_stock_values, CC.latActive and not inhibited,
                                                       CS.out.steeringPressed, hud_alert, hud_control))

    if hud_control.leadDistanceBars != self.lead_distance_bars_last:
      self.distance_bar_frame = self.frame

    if self.frame % self.CCP.ACC_HUD_STEP == 0 and self.CP.openpilotLongitudinalControl:
      if self.CP.flags & VolkswagenFlags.MEB:
        fcw_alert = hud_control.visualAlert == VisualAlert.fcw
        show_distance_bars = self.frame - self.distance_bar_frame < 400
        lead_distance = 0
        if hud_control.leadVisible and self.frame * DT_CTRL > 1.0:
          lead_distance = 8
        can_sends.append(mebcan.create_acc_hud_control(self.packer_pt, self.CAN.pt, self.meb_long_state.acc_status, hud_control.setSpeed * CV.MS_TO_KPH,
                                                       hud_control.leadVisible, hud_control.leadDistanceBars, show_distance_bars,
                                                       lead_distance, fcw_alert))

      else:
        lead_distance = 0
        if hud_control.leadVisible and self.frame * DT_CTRL > 1.0:  # Don't display lead until we know the scaling factor
          lead_distance = 512 if CS.upscale_lead_car_signal else 8
        acc_hud_status = self.CCS.acc_hud_status_value(CS.out.cruiseState.available, CS.out.accFaulted, CC.longActive)
        # FIXME: PQ may need to use the on-the-wire mph/kmh toggle to fix rounding errors
        # FIXME: Detect clusters with vEgoCluster offsets and apply an identical vCruiseCluster offset
        set_speed = hud_control.setSpeed * CV.MS_TO_KPH
        can_sends.append(self.CCS.create_acc_hud_control(self.packer_pt, self.CAN.pt, acc_hud_status, set_speed,
                                                         lead_distance, hud_control.leadDistanceBars))

    # **** Stock ACC Button Controls **************************************** #

    gra_send_ready = self.CP.pcmCruise and CS.gra_stock_values["COUNTER"] != self.gra_acc_counter_last
    send_cancel = CC.cruiseControl.cancel or inhibited
    send_resume = CC.cruiseControl.resume and not self.driver_resume_inhibited
    if gra_send_ready and (send_cancel or send_resume):
      can_sends.append(self.CCS.create_acc_buttons_control(self.packer_pt, self.CAN.ext, CS.gra_stock_values,
                                                           cancel=send_cancel, resume=send_resume))

    if self.driver_resume_inhibited:
      # Drop any unfinished speed-button burst; never send it alongside Cancel.
      self.frames_left = 0
    else:
      can_sends.extend(IntelligentCruiseButtonManagementInterface.update_icbm(self, CS, CC, CC_SP, self.packer_pt, self.CAN.ext, self.frame, gra_send_ready))

    new_actuators = actuators.as_builder()
    new_actuators.torque = self.apply_torque_last / self.CCP.STEER_MAX
    new_actuators.torqueOutputCan = self.apply_torque_last
    new_actuators.curvature = self.apply_curvature_last
    new_actuators.accel = self.accel_last

    self.lead_distance_bars_last = hud_control.leadDistanceBars
    self.gra_acc_counter_last = CS.gra_stock_values["COUNTER"]
    self.frame += 1
    return new_actuators, can_sends
