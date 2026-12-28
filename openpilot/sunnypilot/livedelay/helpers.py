"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.common.params import Params
from openpilot.sunnypilot.selfdrive.controls.lib.sharan_tuning import sharan_lateral_delay


def get_lat_delay(params: Params, stock_lat_delay: float, car_fingerprint: str | None = None) -> float:
  fixed = sharan_lateral_delay(car_fingerprint, None)
  if fixed is not None:
    return fixed

  # Learning on: use lagd. Off: use the fixed steerActuatorDelay + software delay cache.
  if params.get_bool("LagdToggle"):
    return stock_lat_delay

  return float(params.get("LagdValueCache", return_default=True))
