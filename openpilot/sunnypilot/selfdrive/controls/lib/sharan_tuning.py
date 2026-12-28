"""Sharan PQ torque calibration and delay. Do not override the vehicle model or the estimators."""

import math
from ctypes import c_float

SHARAN_FINGERPRINT = "VOLKSWAGEN_SHARAN_MK2"

FIXED_LAT_ACCEL_FACTOR = 1.7  # matches the Sharan entry in torque_data/override.toml
FIXED_LAT_ACCEL_OFFSET = 0.0
FIXED_FRICTION = 0.1
# Reject outliers instead of treating an implausible estimate as a full correction.
MAX_OFFSET = c_float(0.20).value  # m/s^2; compare at the same Float32 precision as cereal
OFFSET_SLEW = 0.02  # m/s^2 per second, including loss of a valid estimate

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
  # Allow one control cycle of sampling skew.
  if healthy and -10_000_000 <= age_ns <= 1_000_000_000 and estimate.valid and estimate.calPerc == 100:
    value = estimate.latAccelOffsetFiltered
    if math.isfinite(value) and abs(value) <= MAX_OFFSET:
      target = value

  current = params.latAccelOffset
  if not math.isfinite(current) or abs(current) > MAX_OFFSET:
    current = FIXED_LAT_ACCEL_OFFSET
  step = OFFSET_SLEW * dt
  params.latAccelOffset = min(max(target, current - step), current + step)


def sharan_lateral_delay(car_fingerprint, original_delay):
  return FIXED_LATERAL_DELAY if is_sharan(car_fingerprint) else original_delay
