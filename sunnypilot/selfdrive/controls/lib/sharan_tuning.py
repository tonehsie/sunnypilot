"""Sharan-only settings shared by torque V0/V1, controls and model prediction.

These switches select consumed values; they do not stop the estimators.
No PID gains, CAN rate limits or Panda safety limits are changed here.
"""

import math
from ctypes import c_float

SHARAN_FINGERPRINT = "VOLKSWAGEN_SHARAN_MK2"

# True: use the estimator. False: consume the corresponding fixed value.
USE_LIVE_STEER_RATIO = True
FIXED_STEER_RATIO = 15.6
USE_LIVE_STIFFNESS_FACTOR = True
FIXED_STIFFNESS_FACTOR = 1.0
USE_LIVE_ANGLE_OFFSET = True
FIXED_ANGLE_OFFSET_DEG = 0.0
USE_LIVE_ROLL = True
FIXED_ROLL = 0.0  # radians

USE_LIVE_LAT_ACCEL_OFFSET = True
FIXED_LAT_ACCEL_FACTOR = 1.7  # matches the Sharan entry in torque_data/override.toml
FIXED_LAT_ACCEL_OFFSET = 0.0
FIXED_FRICTION = 0.1
# Reject outliers instead of treating an implausible estimate as a full correction.
MAX_OFFSET = c_float(0.20).value  # m/s^2; compare at the same Float32 precision as cereal
OFFSET_SLEW = 0.02  # m/s^2 per second, including loss of a valid estimate

USE_LIVE_DELAY = False
FIXED_LATERAL_DELAY = 0.2  # seconds, before each model's original smoothing term


def is_sharan(car_fingerprint):
  return car_fingerprint == SHARAN_FINGERPRINT


def configure_sharan_torque(fingerprint, params, extension) -> bool:
  # The per-frame NNLC flag is always false before the first model packet.
  # Leave configured NNLC vehicles alone even during model warm-up/dropouts.
  if not is_sharan(fingerprint) or (extension.enabled and extension.has_nn_model):
    return False
  params.latAccelFactor = FIXED_LAT_ACCEL_FACTOR
  params.latAccelOffset = FIXED_LAT_ACCEL_OFFSET
  params.friction = FIXED_FRICTION
  return True


def update_sharan_offset(params, estimate, healthy: bool, age_ns: int, dt: float) -> None:
  """Offset-only opt-in, separate from useParams (the whole live torque tuple)."""
  target = FIXED_LAT_ACCEL_OFFSET
  # torqued publishes at 4 Hz. Allow one control cycle of sampling skew.
  if USE_LIVE_LAT_ACCEL_OFFSET and healthy and -10_000_000 <= age_ns <= 1_000_000_000 and estimate.liveValid and estimate.calPerc == 100:
    value = estimate.latAccelOffsetFiltered
    if math.isfinite(value) and abs(value) <= MAX_OFFSET:
      target = value

  current = params.latAccelOffset
  if not math.isfinite(current) or abs(current) > MAX_OFFSET:
    current = FIXED_LAT_ACCEL_OFFSET
  step = OFFSET_SLEW * dt
  params.latAccelOffset = min(max(target, current - step), current + step)


def sharan_live_parameters(car_fingerprint, live_params):
  if not is_sharan(car_fingerprint):
    return live_params

  fixed_fields = (("steerRatio", USE_LIVE_STEER_RATIO, FIXED_STEER_RATIO),
                  ("stiffnessFactor", USE_LIVE_STIFFNESS_FACTOR, FIXED_STIFFNESS_FACTOR),
                  ("angleOffsetDeg", USE_LIVE_ANGLE_OFFSET, FIXED_ANGLE_OFFSET_DEG),
                  ("roll", USE_LIVE_ROLL, FIXED_ROLL))
  if all(use_live for _, use_live, _ in fixed_fields):
    return live_params

  params = live_params.as_builder()
  for field, use_live, value in fixed_fields:
    if not use_live:
      setattr(params, field, value)
  return params


def sharan_lateral_delay(car_fingerprint, original_delay):
  if is_sharan(car_fingerprint) and not USE_LIVE_DELAY:
    return FIXED_LATERAL_DELAY
  return original_delay
