"""3X diagnostic observer. No publishers, modem commands or changes to fixes."""
import math
import struct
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
WEEK_CYCLE = 1024
MAX_ROLLOVER_RESIDUAL_MS = 5000
DR_SOURCES = {0: "dr_gps", 1: "dr_glo", 2: "dr_bds", 6: "dr_sbas"}
MEAS_SOURCES = {"gps": "gps", "glonass": "glo"}
STAGES = {1: "search", 2: "verify", 5: "track"}


def clock_display(week, delta, fix_week):
  """Compare independent reports for display only. Never feed an adjusted value back."""
  if not isinstance(delta, int):
    return week, "?", "?"
  if fix_week == week:
    return week, delta, "0"
  if fix_week is not None and abs(fix_week - week) == WEEK_CYCLE:
    shift = fix_week - week
    residual = delta + shift * WEEK_MS
    if abs(residual) <= MAX_ROLLOVER_RESIDUAL_MS:
      return fix_week, residual, f"{shift:+d}"
  # No corroboration: retain raw fields, not an apparent 19-year clock error.
  return week, delta if abs(delta) <= MAX_ROLLOVER_RESIDUAL_MS else "?", "?"


def float_view(raw):
  """Alternate interpretation of the same four bytes, not a confirmed unit."""
  if not 0 <= raw < 0xffffffff:
    return "?"
  candidate, = struct.unpack("<f", struct.pack("<I", raw))
  return f"{candidate:.8g}" if math.isfinite(candidate) else "?"


class OrbitStats:
  """Passive acquisition counters. No coordinates, ephemeris payloads or Cap'n Proto readers retained."""
  def __init__(self):
    self.reports = 0
    self.svs = set()
    self.xtra = set()
    self.times = {}
    self.previous = {}
    self.errors = {}
    self.fresh = {}
    self.peak = None

  def orbit(self, poly, elapsed, log):
    self.reports += 1
    sv = poly.svId
    # Count distinct, position-bearing v2 polynomials, not simultaneous or used satellites.
    if not poly.hasPosition or not (1 <= sv <= 32 or 65 <= sv <= 96 or 201 <= sv <= 237):
      return
    first = sv not in self.svs
    first_xtra = poly.polyFromXtra and sv not in self.xtra
    if first:
      self.svs.add(sv)
      if len(self.svs) in (1, 4):
        self.times[f"poly{len(self.svs)}_s"] = f"{elapsed:.2f}"
    if first_xtra:
      self.xtra.add(sv)
    if first or first_xtra:
      log.info(f"EG25 orbit: sv={sv} receiver={elapsed:.2f}s first={int(first)} xtra={int(poly.polyFromXtra)} iode={poly.iode}")

  def measurement(self, source, satellites, now):
    if source not in ("gps", "glonass"):
      return
    gps = source == "gps"
    key = "gps_err" if gps else "glo_err"
    # Count only increases on the same tracked satellite in consecutive reports.
    # Unknown baselines, resets, gaps and wraparound are not error bursts.
    stamp, previous = self.previous.get(source, (now, {}))
    counts = {}
    fresh = set()
    for sv in satellites:
      if sv.observationState.raw != 5 or not 0 < sv.svId < 255:
        continue
      if sv.measurementStatus.freshMeasurementIndicator:
        fresh.add(sv.svId)
      n = sv.gpsParityErrorCount if gps else sv.glonassHemmingErrorCount
      if n < (65535 if gps else 255):
        counts[sv.svId] = n
    if 0 < now - stamp <= 2.5:
      for sv_id in counts.keys() & previous.keys():
        delta = counts[sv_id] - previous[sv_id]
        if delta >= 0:
          self.errors[key] = self.errors.get(key, 0) + delta
    self.previous[source] = now, counts
    self.fresh[source] = now, len(fresh)
    total = sum(n for ts, n in self.fresh.values() if 0 <= now - ts < .5)
    self.peak = max(self.peak or 0, total)

  def snapshot(self):
    result = {**self.times, "poly_reports": str(self.reports)}
    if self.reports:
      result["poly_sv"] = str(len(self.svs))
    if self.svs:
      result["xtra_sv"] = str(len(self.xtra))
    if self.peak is not None:
      result["fresh_peak"] = str(self.peak)
    result.update({k: str(v) for k, v in self.errors.items()})
    return result


class SignalStats:
  """First observations, not inferred state transitions or input to any fix decision."""
  def __init__(self):
    self.times = {}
    self.counts = Counter()
    self.resets = {}

  def clock(self, value):
    # clockResets is a receiver counter, not the system RTC or the number of
    # reports. Establish a baseline; a counter decrease makes the delta unknown.
    if not isinstance(value, int) or not 0 <= value < 0xffffffff:
      return
    if not self.resets:
      self.resets = {"reset_first": value, "reset_last": value}
      return
    last = self.resets["reset_last"]
    if value == last and "reset_breaks" in self.resets:
      return
    breaks = self.resets.get("reset_breaks", 0) + int(value < last)
    self.resets.update(reset_last=value, reset_breaks=breaks)
    if breaks:
      self.resets.pop("reset_delta", None)
    else:
      self.resets["reset_delta"] = value - self.resets["reset_first"]

  def observe(self, prefix, satellites, elapsed, *, dr):
    # Count SV entries, not distinct satellites. A carrier reading alone
    # does not imply a fresh measurement, tracking, or use in a position.
    states = set()
    rows = fresh = usable = 0
    signal = False
    for sv in satellites:
      if not 0 < sv.svId < 255:
        continue
      state = sv.observationState.raw
      states.add(state)
      if dr:
        rows += 1
        carrier = sv.carrierNoise > 0
        signal |= carrier
        status = sv.measurementStatus
        if status.freshMeasurementIndicator:
          fresh += 1
          if state == 5 and carrier and not status.measurementNotUsable and not status.tentativeMeasurement:
            usable += 1
    stamp = f"{elapsed:.2f}"
    for state, label in STAGES.items():
      if state in states:
        self.times.setdefault(f"{prefix}_{label}_s", stamp)
    if dr:
      if signal:
        self.times.setdefault(f"{prefix}_signal_s", stamp)
      if usable:
        self.times.setdefault(f"{prefix}_usable_s", stamp)
      # A received empty report is zero. Absent sources remain unknown.
      self.counts[prefix+"_rows"] += rows
      self.counts[prefix+"_fresh"] += fresh
      self.counts[prefix+"_usable"] += usable

  def snapshot(self):
    return {**self.times, **{k: str(v) for data in (self.counts, self.resets) for k, v in data.items()}}

  def summary(self, first_fix):
    parts = []
    if not first_fix:
      for p in (*MEAS_SOURCES.values(), *DR_SOURCES.values()):
        times = [self.times.get(f"{p}_{k}_s", "?") for k in STAGES.values()]
        if p+"_rows" in self.counts or any(v != "?" for v in times):
          parts.append(f"{p}_stages_s=" + "/".join(times))
        if p+"_rows" in self.counts:
          parts.append(f"{p}_counts=" + "/".join(str(self.counts[p+"_"+k]) for k in ("rows", "fresh", "usable")))
    parts.extend(f"{k}={v}" for k, v in self.resets.items())
    return " ".join(parts)


class Acquisition:
  """Bounded snapshots for diagnosis only. No coordinates or retained Cap'n Proto readers."""
  def __init__(self, start):
    self.start = start
    self.samples = {}
    self.milestones = {}
    self.peak = 0

  def recent(self, now):
    return {k: rows for k, (stamp, rows) in self.samples.items() if 0 <= now - stamp <= 2.5}

  def observe(self, source, satellites, now):
    if source not in ("gps", "glonass"):
      return
    rows = {}
    for sv in satellites:
      status = getattr(sv, "measurementStatus", None)
      if status is None:
        continue
      rows[sv.svId] = (sv.observationState.raw == 5, status.satelliteTimeIsKnown, status.measurementNotUsable,
                       status.tentativeMeasurement, status.multipathIndicator, status.imdJammingIndicator,
                       status.lteB13TxJammingIndicator)
    self.samples[source] = now, rows
    if rows:
      tracked, known, candidates, _, _ = self.counts(self.recent(now))
      self.peak = max(self.peak, candidates)
      for key, hit in (("track_s", tracked), ("known_s", known), ("four_s", candidates >= 4)):
        if hit:
          self.milestones.setdefault(key, now - self.start)

  @staticmethod
  def counts(recent):
    tracked = known = candidates = blocked = flagged = 0
    for rows in recent.values():
      for track, timed, bad, tentative, multi, imd, lte in rows.values():
        if track:
          tracked += 1
          known += int(timed)
          blocked += int(bad or tentative)
          candidates += int(timed and not bad and not tentative)
          flagged += int(multi or imd or lte)
    return tracked, known, candidates, blocked, flagged

  def snapshot(self, now, log, event):
    recent = self.recent(now)
    for source, rows in recent.items():
      if rows:
        flags = [f"{n}:" + "".join(c if b else "-" for c, b in zip("TKXPMIL", values, strict=True))
                 for n, values in rows.items()]
        log.info(f"EG25 sv: boot={now:.1f}s event={event} source={source} flags=" + ",".join(flags))
    timing = " ".join(f"{k}={self.milestones[k]:.1f}" if k in self.milestones else f"{k}=?"
                      for k in ("track_s", "known_s", "four_s"))
    if not any(recent.values()):
      return f"{timing} sv_snapshot=unavailable peak_candidates={self.peak}"
    tracked, known, candidates, blocked, flagged = self.counts(recent)
    return (f"{timing} sv_tracked={tracked} sv_known={known} sv_candidates={candidates} " +
            f"sv_blocked={blocked} sv_flagged={flagged} peak_candidates={self.peak}")


def _run_observer(observer):
  # All optional imports, tty/file access and report building stay off the DIAG loop.
  try:
    from openpilot.system.qcomgpsd.nmea import monitor
    monitor(observer)
  except Exception as exc:
    observer.log.warning(f"EG25 NMEA: monitor unavailable ({type(exc).__name__})")


def start_observer(observer):
  try:
    import threading
    threading.Thread(target=_run_observer, args=(observer,), name="eg25-nmea", daemon=True).start()
  except Exception:
    observer.log.warning("EG25 NMEA: background monitor unavailable")


class GnssHealth:
  def __init__(self, log):
    self.log = log
    self.start = self.next_log = time.monotonic()
    self.acquisition = Acquisition(self.start)
    self.orbits = OrbitStats()
    self.orbit_snapshot = self.orbits.snapshot()
    self.signals = SignalStats()
    self.signal_snapshot = {}
    self.reports = {}
    self.tracking_since = self.last_report = self.last_position = self.last_fix = None
    self.position_count = self.invalid_count = self.good_run = 0
    self.raw_count = self.drop_source = self.drop_week = self.bad_week = 0
    self.last_source = self.last_week = self.last_drop_source = None
    self.sources = Counter()
    self.raw_codes = Counter()
    self.source2_codes = Counter()
    self.code64 = Counter()
    self.pending_position = self.week_reference = None
    self.first_source2 = None
    self.first_source1 = self.first_valid_s = None
    self.latest = self.latest2 = self.clock_sample = None
    self.first_fix = self.requested = False
    self.loss_start = None
    self.loss_count = self.loss_invalid = 0
    self.quality = "none"
    self.log.info(f"EG25 health: waiting for measurements boot={self.start:.1f}s")
    start_observer(self)

  def orbit(self, poly):
    try:
      self.orbits.orbit(poly, time.monotonic() - self.start, self.log)
      if not self.first_fix:
        self.orbit_snapshot = self.orbits.snapshot()
    except Exception:
      # A missing optional field must never interrupt native reports or health.
      return

  def raw_position(self, report):
    # Count before either native early return. Never retain a location or payload.
    self.raw_count += 1
    self.last_source = report["u_PosSource"]
    self.last_week = report["w_GpsWeekNumber"]
    self.sources[self.last_source] += 1
    code = report.get("u_FailureCode")
    if code is not None:
      self.raw_codes[code] += 1
    self.pending_position = None
    now = time.monotonic()
    # Keep only decoded counters. A source 4/8 report must not replace the
    # most recent source 2 satellite counts between periodic summaries.
    used = []
    for name in ("Gps", "Glo", "Bds"):
      n = report.get(f"u_Num{name}SvsUsed")
      total = report.get(f"u_Total{name}Svs")
      used.append(str(n) if n is not None and n != 255 and (total is None or n <= total) else "?")
    self.latest = (now, code, "/".join(used))
    if self.last_source == 1 and self.first_source1 is None:
      self.first_source1 = now - self.start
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
    else:
      # qcomgpsd calls position() immediately after publishing this report.
      self.pending_position = (self.last_week, code)
    if code == 64 and self.pending_position is None:
      self.code64["filtered"] += 1

  def receiver_clock(self, report):
    # OEMDRE v2: use the receiver's own week, time of week and leap data.
    # No clock is set here. The comparison includes reporting/transport delay.
    week, tow = report.gpsWeek, report.gpsMilliseconds
    unc, leap = report.gpsClockTimeUncertaintyMs, report.gpsLeapSeconds
    delta = "?"
    if 0 < week < 0xffff and 0 <= tow < WEEK_MS and 0 < leap < 64 and report.gpsLeapSecondsUncertainty == 0:
      delta = round(week * WEEK_MS + tow + (GPS_EPOCH - leap - time.time()) * 1000)  # noqa: TID251 - compare absolute GPS and system timestamps
    now = time.monotonic()
    self.clock_sample = (now, week, tow, unc, report.gpsClockSource, delta)
    try:
      self.signals.clock(getattr(report, "clockResets", None))
      if not self.first_fix:
        source = getattr(report, "source", None)
        prefix = DR_SOURCES.get(getattr(source, "raw", source))
        if prefix:
          self.signals.observe(prefix, report.sv, now - self.start, dr=True)
    except Exception:
      # Optional DR fields must not disable ordinary measurement diagnostics.
      pass
    if not self.first_fix:
      # Replace the history snapshot; even malformed SV rows may carry a good clock sample.
      self.signal_snapshot = self.signals.snapshot()

  def diagnostics(self):
    now = time.monotonic()
    src = ",".join(f"{k}:{self.sources[k]}" for k in SOURCES)
    other = self.raw_count - sum(self.sources[k] for k in SOURCES)
    def codes(counts):
      return ",".join(f"{k}:{n}" for k, n in counts.most_common(8)) or "-"

    first = "none" if self.first_source2 is None else f"{self.first_source2:.1f}"
    parts = [f"src={src},other:{other} first2_s={first} raw_code_counts={codes(self.raw_codes)} " +
             f"raw_code2_counts={codes(self.source2_codes)} code64_valid={self.code64['valid']} " +
             f"code64_invalid={self.code64['invalid']} code64_filtered={self.code64['filtered']} losses={self.loss_count}"]
    for suffix, sample in (("", self.latest), ("2", self.latest2)):
      if sample is not None:
        stamp, code, used = sample
        parts.append(f"raw_code{suffix}={code} used{suffix}={used} age{suffix}_s={now-stamp:.1f}")
    if self.clock_sample is None or now - self.clock_sample[0] > MAX_GAP:
      parts.append("rx_clock=unavailable")
    else:
      stamp, week, tow, unc, source, delta = self.clock_sample
      ref = self.week_reference
      fix_week = ref[1] if ref is not None and 0 <= now - ref[0] <= MAX_GAP else None
      shown, residual, shift = clock_display(week, delta, fix_week)
      parts.append(f"rx_week_raw={week} rx_week={shown} week_shift={shift} tow_ms={tow} " +
                   f"unc_u32={unc} unc_f32={float_view(unc)} clock_src={source} " +
                   f"gps_minus_wall_ms={residual} raw_delta_ms={delta} clock_age_s={now-stamp:.1f}")
    parts.extend(f"{k}={v}" for k, v in self.orbit_snapshot.items())
    if signal := self.signals.summary(self.first_fix):
      parts.append(signal)
    return " ".join(parts)

  def raw_summary(self):
    return (f"raw={self.raw_count} drop_src={self.drop_source} drop_week={self.drop_week} " +
            f"bad_week={self.bad_week} last_src={self.last_source} last_week={self.last_week} " +
            f"last_drop_src={self.last_drop_source} {self.diagnostics()}")

  def _note_loss(self, start, now, reason):
    self.loss_count += 1
    self.loss_start = start
    self.loss_invalid = 0
    self.log.info(f"EG25 health: fix lost boot={start:.1f}s reason={reason} detected_boot={now:.1f}s " +
                  f"last_fix_boot={self.last_fix:.1f}s losses={self.loss_count} {self.progress(now, reason)}")

  def progress(self, now, state=None):
    """Correlate recent measurements with published fixes. Never infer a fix from counts."""
    if state is None:
      if self.last_position is None or now - self.last_position > MAX_GAP:
        state = "no_position"
      elif self.good_run == 0:
        state = "invalid"
      else:
        state = "fixed"
    try:
      recent = self.acquisition.recent(now)
      tracked, known, candidates, _, _ = self.acquisition.counts(recent)
      stage = "unavailable"
      if any(recent.values()):
        if not tracked:
          stage = "searching"
        elif not known:
          stage = "waiting_sv_time"
        elif candidates < 4:
          stage = "few_candidates"
        else:
          stage = "four_or_more"
      four = self.acquisition.milestones.get("four_s")
      wait = "?"
      if four is not None and not self.first_fix and state in ("first_fix", "no_position", "invalid"):
        wait = f"{max(0., now - self.start - four):.1f}"
      return f"position_state={state} sv_stage={stage} since_four_s={wait}"
    except Exception:
      return f"position_state={state} sv_stage=unavailable since_four_s=?"

  def _check_gap(self, now):
    if self.first_fix and self.loss_start is None and now - self.last_position > MAX_GAP:
      self._note_loss(self.last_position + MAX_GAP, now, "no_position")

  def _note_position(self, now, valid):
    # Use the published status, never the raw byte, to classify individual reports.
    week, code = self.pending_position or (None, None)
    self.pending_position = None
    self.week_reference = (now, week) if valid and week is not None and 0 < week < 0xffff else None
    if code == 64:
      self.code64["valid" if valid else "invalid"] += 1
    if not self.first_fix:
      return
    self._check_gap(now)
    if not valid:
      if self.loss_start is None:
        self._note_loss(now, now, "invalid")
      self.loss_invalid += 1
    elif self.loss_start is not None:
      self.log.info(f"EG25 health: fix restored boot={now:.1f}s duration_s={now-self.loss_start:.1f} " +
                    f"valid_gap_s={now-self.last_fix:.1f} invalid_run={self.loss_invalid} losses={self.loss_count} " +
                    f"{self.progress(now, 'restored')}")
      self.loss_start = None

  def _satellites(self, now, event=None, source=None, sv=None):
    try:
      if source is not None:
        self.acquisition.observe(source, sv, now)
      if event:
        return self.acquisition.snapshot(now, self.log, event)
    except Exception:
      # Optional fields must not disable normal health or pending-assistance logic.
      if source is not None:
        self.acquisition.samples.pop(source, None)
    return "sv_snapshot=unavailable"

  def position(self, gps):
    now = time.monotonic()
    self.position_count += 1
    self.quality = round(gps.verticalAccuracy, 2) if math.isfinite(gps.verticalAccuracy) else "nonfinite"
    paired = self.pending_position is not None
    self._note_position(now, gps.hasFix)
    if gps.hasFix:
      if not self.first_fix:
        # Freeze the snapshot before publishing first_valid_s to the history thread.
        if paired and self.latest2 is not None:
          self.orbit_snapshot = {**self.orbit_snapshot, "used_fix": self.latest2[2]}
        self.first_valid_s = now - self.start
        self.log.info(f"EG25 health: first fix boot={now:.1f}s receiver={now-self.start:.1f}s quality={self.quality} " +
                      f"pos={self.position_count} invalid={self.invalid_count} {self.raw_summary()} " +
                      f"{self._satellites(now, 'first')} {self.progress(now, 'first_fix')}")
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
    self._check_gap(now)
    source = str(report.source)
    if self.last_report is not None and now - self.last_report > MAX_GAP:
      self.tracking_since = None
      self.reports.clear()
    self.last_report = now
    sv = report.sv
    if not self.first_fix:
      if source in MEAS_SOURCES:
        try:
          self.signals.observe(MEAS_SOURCES[source], sv, now - self.start, dr=False)
          self.signal_snapshot = self.signals.snapshot()
        except Exception:
          pass
      try:
        self.orbits.measurement(source, sv, now)
        self.orbit_snapshot = self.orbits.snapshot()
      except Exception:
        self.orbits.previous.pop(source, None)
        self.orbits.fresh.pop(source, None)
    tracks = sum(s.observationState.raw == 5 for s in sv)
    self.reports[source] = (now, tracks, len(sv), max((s.carrierNoise for s in sv), default=0))
    recent = {k: v for k, v in self.reports.items() if now - v[0] <= 2.5}
    if not any(v[1] for v in recent.values()) or (self.last_fix is not None and now - self.last_fix <= MAX_GAP):
      self.tracking_since = None
    elif self.tracking_since is None:
      self.tracking_since = now
    age = now - self.tracking_since if self.tracking_since is not None else 0.
    snapshot = self._satellites(now, "sample" if now >= self.next_log else None, source, sv)
    if now >= self.next_log:
      self.next_log = now + LOG_INTERVAL
      details = " ".join(f"{k}={n}/{count} peak_raw={peak}" for k, (_, n, count, peak) in recent.items())
      self.log.info(f"EG25 health: boot={now:.1f}s tracked/listed {details} pos={self.position_count} " +
                    f"invalid={self.invalid_count} last_quality={self.quality} tracked_without_fix={age:.0f}s " +
                    f"{self.raw_summary()} {snapshot} {self.progress(now)}")
    if age >= STALL and not self.requested:
      self.requested = True
      reason = "no position" if self.last_position is None or now - self.last_position > MAX_GAP else "invalid position"
      self.log.warning(f"EG25 health: {reason} despite tracking for {age:.0f}s; queue offroad assistance {self.progress(now)}")
      if not PENDING.exists():
        PENDING.touch(mode=0o600, exist_ok=False)
