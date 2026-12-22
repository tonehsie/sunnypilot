"""3X diagnostic observer. No publishers, modem commands or changes to fixes."""
import math
import time
from pathlib import Path

PENDING = Path("/dev/shm/eg25-assist.pending")
MAX_GAP = 5.
STALL = 180.
LOG_INTERVAL = 60.


class GnssHealth:
  def __init__(self, log):
    self.log = log
    self.start = self.next_log = time.monotonic()
    self.reports = {}
    self.tracking_since = self.last_report = self.last_position = self.last_fix = None
    self.position_count = self.invalid_count = self.good_run = 0
    self.raw_count = self.drop_source = self.drop_week = self.bad_week = 0
    self.last_source = self.last_week = self.last_drop_source = None
    self.first_fix = self.requested = False
    self.quality = "none"
    self.log.info(f"EG25 health: waiting for measurements boot={self.start:.1f}s")

  def raw_position(self, report):
    # Count before either native early return. Never retain a location or payload.
    self.raw_count += 1
    self.last_source = report["u_PosSource"]
    self.last_week = report["w_GpsWeekNumber"]
    if self.last_week >= 0xffff:
      self.bad_week += 1
    if self.last_source != 2:
      self.drop_source += 1
      self.last_drop_source = self.last_source
    elif self.last_week >= 0xffff:
      self.drop_week += 1

  def raw_summary(self):
    return (f"raw={self.raw_count} drop_src={self.drop_source} drop_week={self.drop_week} "
            f"bad_week={self.bad_week} last_src={self.last_source} last_week={self.last_week} "
            f"last_drop_src={self.last_drop_source}")

  def position(self, gps):
    now = time.monotonic()
    self.position_count += 1
    self.quality = round(gps.verticalAccuracy, 2) if math.isfinite(gps.verticalAccuracy) else "nonfinite"
    if gps.hasFix:
      if not self.first_fix:
        self.log.info(f"EG25 health: first fix boot={now:.1f}s receiver={now-self.start:.1f}s quality={self.quality} "
                      f"pos={self.position_count} invalid={self.invalid_count} {self.raw_summary()}")
        self.first_fix = True
      self.good_run = self.good_run + 1 if self.last_fix is not None and now - self.last_fix <= MAX_GAP else 1
      self.last_fix = now
      self.tracking_since = None
      if self.good_run == 3:
        if PENDING.exists():
          PENDING.unlink(missing_ok=True)
          self.log.info("EG25 health: stable fixes, cancelled pending assistance")
        self.requested = False
    else:
      self.good_run = 0
      self.invalid_count += 1
    self.last_position = now

  def measurement(self, report):
    now = time.monotonic()
    source = str(report.source)
    if self.last_report is not None and now - self.last_report > MAX_GAP:
      self.tracking_since = None
      self.reports.clear()
    self.last_report = now
    sv = report.sv
    tracks = sum(s.observationState.raw == 5 for s in sv)
    self.reports[source] = (now, tracks, len(sv), max((s.carrierNoise for s in sv), default=0))
    recent = {k: v for k, v in self.reports.items() if now - v[0] <= 2.5}
    if not any(v[1] for v in recent.values()) or (self.last_fix is not None and now - self.last_fix <= MAX_GAP):
      self.tracking_since = None
    elif self.tracking_since is None:
      self.tracking_since = now
    age = now - self.tracking_since if self.tracking_since is not None else 0.
    if now >= self.next_log:
      self.next_log = now + LOG_INTERVAL
      details = " ".join(f"{k}={n}/{count} peak_raw={peak}" for k, (_, n, count, peak) in recent.items())
      self.log.info(f"EG25 health: boot={now:.1f}s tracked/listed {details} pos={self.position_count} "
                    f"invalid={self.invalid_count} last_quality={self.quality} tracked_without_fix={age:.0f}s "
                    f"{self.raw_summary()}")
    if age >= STALL and not self.requested:
      self.requested = True
      reason = "no position" if self.last_position is None or now - self.last_position > MAX_GAP else "invalid position"
      self.log.warning(f"EG25 health: {reason} despite tracking for {age:.0f}s; queue offroad assistance")
      if not PENDING.exists():
        PENDING.touch(mode=0o600, exist_ok=False)
