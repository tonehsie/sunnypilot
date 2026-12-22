"""3X diagnostic observer. No publishers, modem commands or changes to fixes."""
import math
import time
from collections import Counter
from pathlib import Path

PENDING = Path("/dev/shm/eg25-assist.pending")
MAX_GAP = 5.
STALL = 180.
LOG_INTERVAL = 60.
SOURCES = (0, 1, 2, 3, 4, 8)
WEEK_MS = 604800000
GPS_EPOCH = 315964800


class GnssHealth:
  def __init__(self, log):
    self.log = log
    self.start = self.next_log = time.monotonic()
    self.reports = {}
    self.tracking_since = self.last_report = self.last_position = self.last_fix = None
    self.position_count = self.invalid_count = self.good_run = 0
    self.raw_count = self.drop_source = self.drop_week = self.bad_week = 0
    self.last_source = self.last_week = self.last_drop_source = None
    self.sources = Counter()
    self.failure_codes = Counter()
    self.source2_codes = Counter()
    self.first_source2 = None
    self.latest = self.latest2 = self.clock_sample = None
    self.first_fix = self.requested = False
    self.quality = "none"
    self.log.info(f"EG25 health: waiting for measurements boot={self.start:.1f}s")

  def raw_position(self, report):
    # Count before either native early return. Never retain a location or payload.
    self.raw_count += 1
    self.last_source = report["u_PosSource"]
    self.last_week = report["w_GpsWeekNumber"]
    self.sources[self.last_source] += 1
    code = report.get("u_FailureCode")
    if code is not None:
      self.failure_codes[code] += 1
    now = time.monotonic()
    # Keep only decoded counters. A source 4/8 report must not replace the
    # most recent source 2 satellite counts between periodic summaries.
    used = []
    for name in ("Gps", "Glo", "Bds"):
      n = report.get(f"u_Num{name}SvsUsed")
      total = report.get(f"u_Total{name}Svs")
      used.append(str(n) if n is not None and n != 255 and (total is None or n <= total) else "?")
    self.latest = (now, code, "/".join(used))
    if self.last_source == 2:
      if code is not None:
        self.source2_codes[code] += 1
      if self.first_source2 is None:
        self.first_source2 = now - self.start
      self.latest2 = self.latest
    if self.last_week >= 0xffff:
      self.bad_week += 1
    if self.last_source != 2:
      self.drop_source += 1
      self.last_drop_source = self.last_source
    elif self.last_week >= 0xffff:
      self.drop_week += 1

  def receiver_clock(self, report):
    # OEMDRE v2: use the receiver's own week, time of week and leap data.
    # No clock is set here. The comparison includes reporting/transport delay.
    week, tow = report.gpsWeek, report.gpsMilliseconds
    unc, leap = report.gpsClockTimeUncertaintyMs, report.gpsLeapSeconds
    delta = "?"
    if 0 < week < 0xffff and 0 <= tow < WEEK_MS and 0 < leap < 64 and report.gpsLeapSecondsUncertainty == 0:
      delta = round(week * WEEK_MS + tow + (GPS_EPOCH - leap - time.time()) * 1000)
    self.clock_sample = (time.monotonic(), week, tow, unc, report.gpsClockSource, delta)

  def diagnostics(self):
    now = time.monotonic()
    src = ",".join(f"{k}:{self.sources[k]}" for k in SOURCES)
    other = self.raw_count - sum(self.sources[k] for k in SOURCES)
    def codes(counts):
      return ",".join(f"{k}:{n}" for k, n in counts.most_common(8)) or "-"

    first = "none" if self.first_source2 is None else f"{self.first_source2:.1f}"
    parts = [f"src={src},other:{other} first2_s={first} failure_counts={codes(self.failure_codes)} "
             f"failure2_counts={codes(self.source2_codes)}"]
    for suffix, sample in (("", self.latest), ("2", self.latest2)):
      if sample is not None:
        stamp, code, used = sample
        parts.append(f"failure{suffix}={code} used{suffix}={used} age{suffix}_s={now-stamp:.1f}")
    if self.clock_sample is None or now - self.clock_sample[0] > MAX_GAP:
      parts.append("rx_clock=unavailable")
    else:
      stamp, week, tow, unc, source, delta = self.clock_sample
      parts.append(f"rx_week={week} tow_ms={tow} unc_ms={unc if unc != 0xffffffff else '?'} "
                   f"clock_src={source} gps_minus_wall_ms={delta} clock_age_s={now-stamp:.1f}")
    return " ".join(parts)

  def raw_summary(self):
    return (f"raw={self.raw_count} drop_src={self.drop_source} drop_week={self.drop_week} "
            f"bad_week={self.bad_week} last_src={self.last_source} last_week={self.last_week} "
            f"last_drop_src={self.last_drop_source} {self.diagnostics()}")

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
