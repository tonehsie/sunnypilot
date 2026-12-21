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
    self.first_fix = self.requested = False
    self.quality = "none"
    self.log.info(f"EG25 health: waiting for measurements boot={self.start:.1f}s")

  def position(self, gps):
    now = time.monotonic()
    self.position_count += 1
    self.quality = round(gps.verticalAccuracy, 2) if math.isfinite(gps.verticalAccuracy) else "nonfinite"
    if gps.hasFix:
      if not self.first_fix:
        self.log.info(f"EG25 health: first fix boot={now:.1f}s receiver={now-self.start:.1f}s quality={self.quality}")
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
                    f"invalid={self.invalid_count} last_quality={self.quality} tracked_without_fix={age:.0f}s")
    if age >= STALL and not self.requested:
      self.requested = True
      reason = "no position" if self.last_position is None or now - self.last_position > MAX_GAP else "invalid position"
      self.log.warning(f"EG25 health: {reason} despite tracking for {age:.0f}s; queue offroad assistance")
      if not PENDING.exists():
        PENDING.touch(mode=0o600, exist_ok=False)
