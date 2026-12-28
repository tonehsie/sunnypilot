import math
from types import SimpleNamespace

from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.sunnypilot.livedelay.helpers import get_lat_delay
from openpilot.sunnypilot.selfdrive.controls.lib import sharan_tuning as tune


class TestSharanTuning:
  def setup_method(self):
    self.params = car.CarParams.LateralTorqueTuning.new_message()
    self.ext = SimpleNamespace(enabled=False, has_nn_model=False)
    assert tune.configure_sharan_torque(tune.SHARAN_FINGERPRINT, self.params, self.ext)
    self.msg = log.LateralTorqueParameters.new_message(
      valid=True, useParams=False, calPerc=100, latAccelOffsetFiltered=-0.1307,
      latAccelFactorFiltered=1.57, frictionCoefficientFiltered=0.15, latAccelOffsetRaw=0.18)

  def step(self, healthy=True, age_ns=0):
    tune.update_sharan_offset(self.params, self.msg, healthy, age_ns, 0.01)
    return self.params.latAccelOffset

  def test_offset_only_with_or_without_full_tuple(self):
    for use_all, target in ((False, -0.1307), (True, 0.14)):
      self.msg.useParams = use_all
      self.msg.latAccelOffsetFiltered = target
      for _ in range(1500):
        last = self.params.latAccelOffset
        assert abs(self.step() - last) <= 0.000201
      assert math.isclose(self.params.latAccelOffset, target, abs_tol=1e-6)
      assert math.isclose(self.params.latAccelFactor, 1.7, abs_tol=1e-6)
      assert math.isclose(self.params.friction, 0.1, abs_tol=1e-6)

  def test_reject_bad_data_and_fade_to_zero(self):
    for invalid in (math.nan, math.inf, -math.inf, 0.3, -0.3):
      self.msg.latAccelOffsetFiltered = invalid
      assert self.step() == 0
    self.msg.latAccelOffsetFiltered = -0.15
    assert self.step(False) == 0
    assert self.step(age_ns=1_000_000_001) == 0
    assert self.step(age_ns=-50_000_000) == 0
    self.msg.valid = False
    assert self.step() == 0
    self.msg.valid = True
    self.msg.calPerc = 99
    assert self.step() == 0
    self.msg.calPerc = 100
    for _ in range(100):
      self.step()
    assert math.isclose(self.step(False), -0.0198, abs_tol=1e-6)
    for _ in range(102):
      self.step(False)
    assert self.params.latAccelOffset == 0

  def test_offset_float32_boundary_and_recovery(self):
    self.params.latAccelOffset = math.nan
    self.msg.latAccelOffsetFiltered = 0.2
    for _ in range(1100):
      self.step()
    assert self.params.latAccelOffset == self.msg.latAccelOffsetFiltered
    self.msg.latAccelOffsetFiltered = 0.2001
    assert math.isclose(self.step(), 0.1998, abs_tol=1e-6)

  def test_no_override_on_other_vehicles_or_real_nn_model(self):
    self.params.latAccelFactor = 2.6
    assert not tune.configure_sharan_torque("OTHER", self.params, self.ext)
    self.ext.enabled = self.ext.has_nn_model = True
    assert not tune.configure_sharan_torque(tune.SHARAN_FINGERPRINT, self.params, self.ext)
    assert math.isclose(self.params.latAccelFactor, 2.6, abs_tol=1e-6)

  def test_fixed_delay_only_for_sharan_preserves_upstream_toggle(self):
    for live in (True, False):
      params = SimpleNamespace(get_bool=lambda key, live=live: live, get=lambda key, return_default: 0.37)
      assert get_lat_delay(params, 0.49, "OTHER") == (0.49 if live else 0.37)
      assert tune.sharan_lateral_delay("OTHER", 0.49) == 0.49
    assert get_lat_delay(None, 0.49, tune.SHARAN_FINGERPRINT) == 0.2
    assert tune.sharan_lateral_delay(tune.SHARAN_FINGERPRINT, 0.49) == 0.2
