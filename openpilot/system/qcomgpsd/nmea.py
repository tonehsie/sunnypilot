"""Passive EG25 USB NMEA diagnostics. No AT commands, tty configuration or publishers."""
import errno
import fcntl
import os
import re
import select
import stat
import struct
import sys
import termios
import time
from collections import Counter
from pathlib import Path

from openpilot.system.qcomgpsd.fix_history import KINDS, METRICS, History, first_track

PORT = Path("/dev/ttyUSB1")
TTY = Path("/sys/class/tty")
DISABLE = Path("/data/disable_eg25_nmea")
LIMIT = 1800.
MAX_LINE = 128
FOLLOW_UP = 60.
READ_BUDGET = 16


def coordinate(value, direction, limit):
  # Validate in memory only. Never return, log or store a position or raw sentence.
  width = 2 if limit == 90 else 3
  if direction not in (("N", "S") if width == 2 else ("E", "W")):
    return False
  if not re.fullmatch(r"[0-9]{4,5}(?:\.[0-9]+)?", value) or len(value.split(".")[0]) != width+2:
    return False
  deg, minutes = int(value[:width]), float(value[width:])
  return minutes < 60 and (deg < limit or (deg == limit and minutes == 0))


def checked_fields(line):
  """Validate framing and checksum before attributing a sentence to a type."""
  if len(line) > MAX_LINE or not line.startswith(b"$") or not re.fullmatch(rb"\*[0-9A-Fa-f]{2}", line[-3:]):
    return None, "format"
  checksum = 0
  for ch in line[1:-3]:
    if not 32 <= ch <= 126 or ch in (36, 42):
      return None, "format"
    checksum ^= ch
  if checksum != int(line[-2:], 16):
    return None, "checksum"
  fields = line[1:-3].decode("ascii").split(",")
  if len(fields) < 2 or not re.fullmatch("[A-Z]{2}[A-Z0-9]{3}", fields[0]):
    return None, "format"
  return fields, None


class Stream:
  def __init__(self):
    self.tail = b""
    self.discard_line = False
    self.gga = self.rmc = self.quality = self.used = None
    self.claim_s = self.claim_q = self.claim_used = None
    self.last_quality = self.last_used = None
    self.seen = False
    self.first_byte = self.first_fresh = None
    self.total = self.discarded = self.reads = self.polls = self.backlog = 0
    self.peak_queue = None
    self.listen_s = 0.
    self.counts = Counter()

  def received(self, size, elapsed, *, buffered=False):
    if self.first_byte is None:
      self.first_byte = elapsed
    self.total += size
    if buffered:
      self.discarded += size
    else:
      self.reads += 1
      if self.first_fresh is None:
        self.first_fresh = elapsed

  def feed(self, data, elapsed):
    if not data:
      return
    self.received(len(data), elapsed)
    parts = (self.tail + data.replace(b"\r", b"\n")).split(b"\n")
    last = parts.pop()
    for line in parts:
      if self.discard_line:
        self.discard_line = False
      elif line:
        self.parse(line, elapsed)
    # Count an overlong fragmented line once; never parse its suffix as a new sentence.
    if not self.discard_line and len(last) > MAX_LINE:
      self.counts["format"] += 1
      self.discard_line = True
    self.tail = b"" if self.discard_line else last

  def parse(self, line, elapsed):
    f, error = checked_fields(line)
    if error:
      self.counts[error] += 1
      return
    kind = f[0][2:]
    self.counts[kind if kind in KINDS else "other"] += 1
    # Count auxiliary sentence types without treating them as position fixes.
    if kind not in ("GGA", "RMC") or f[0][:2] not in ("GP", "GN", "GL", "GA", "GB", "BD"):
      return
    if len(f) < 10:
      self.counts["format"] += 1
      return
    if kind == "GGA":
      if not re.fullmatch("[0-8]", f[6]):
        self.counts["format"] += 1
        return
      quality = int(f[6])
      used = int(f[7]) if re.fullmatch("[0-9]{1,2}", f[7]) else None
      # Claim is diagnostic only, even with blank UTC, missing coordinates or zero satellites.
      if quality in (1, 2, 3, 4, 5):
        if self.claim_s is None:
          self.claim_s, self.claim_q, self.claim_used = elapsed, quality, used
        if used == 0:
          self.counts["zero_used"] += 1
    if not f[1]:
      self.counts["blank_time"] += 1
      return
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9](?:\.[0-9]+)?", f[1]):
      self.counts["format"] += 1
      return
    if kind == "GGA":
      if used is None:
        self.counts["format"] += 1
        return
      self.seen = True
      self.last_quality, self.last_used = quality, used
      if quality in (1, 2, 3, 4, 5):
        if not (coordinate(f[2], f[3], 90) and coordinate(f[4], f[5], 180)):
          self.counts["format"] += 1
        elif used > 0 and self.gga is None:
          self.gga, self.quality, self.used = elapsed, quality, used
    elif f[2] not in ("A", "V"):
      self.counts["format"] += 1
    else:
      self.seen = True
      # Reject estimated, manual, simulated and invalid modes. Legacy RMC may omit mode.
      if f[2] == "A" and (len(f) <= 12 or f[12] in ("A", "D", "F", "R", "P")):
        if not (coordinate(f[3], f[4], 90) and coordinate(f[5], f[6], 180)):
          self.counts["format"] += 1
        elif self.rmc is None:
          self.rmc = elapsed

  def status(self, age):
    if self.first is not None:
      return "valid"
    if self.seen:
      return "searching"
    if self.first_fresh is not None:
      return "unparsed" if not any(self.counts[k] for k in (*KINDS, "other")) else "no_position_sentence"
    return "no_bytes" if age >= 30 else "listening"

  @property
  def first(self):
    return min((t for t in (self.gga, self.rmc) if t is not None), default=None)


def interface(name, number):
  tty = TTY / name
  device = (tty / "device").resolve(strict=True)
  for node in (device, *device.parents):
    attr = node / "bInterfaceNumber"
    if attr.is_file():
      return node.parent if attr.read_text().strip() == number else None
  return None


def nmea_device():
  # EG25-G on this 3X: DIAG interface 00; NMEA 01. Never guess an AT/DIAG fallback.
  parent = interface("ttyUSB1", "01")
  if parent is None or parent != interface("ttyUSB0", "00"):
    return False
  return ((parent / "idVendor").read_text().strip().lower() == "2c7c" and
          (parent / "idProduct").read_text().strip().lower() == "0125")


def read_available(fd):
  # With VMIN=0 a quiet tty may return b"" without a hang-up. Poll before reading.
  if not select.select([fd], [], [], 0)[0]:
    return None
  try:
    data = os.read(fd, 4096)
  except BlockingIOError:
    return None
  if not data:
    raise OSError(errno.ENODEV, "NMEA disconnected")
  return data


def drain(fd, stream, start):
  """Bound each wakeup, including on a tty that hands out just one line per read."""
  stream.polls += 1
  if not select.select([fd], [], [], 0)[0]:
    return False
  try:
    queued, = struct.unpack("=i", fcntl.ioctl(fd, termios.FIONREAD, bytes(4)))
    stream.peak_queue = max(queued, stream.peak_queue or 0)
  except (OSError, AttributeError, ValueError, struct.error):
    pass  # Optional metric. Neither a missing ioctl nor zero bytes proves the port is empty.
  for _ in range(READ_BUDGET):
    data = read_available(fd)
    if data is None:
      return False
    stream.feed(data, time.monotonic()-start)
  if select.select([fd], [], [], 0)[0]:
    stream.backlog += 1
    return True
  return False


def open_reader(stream=None, start=None):
  if not nmea_device():
    return None, "wrong_device"
  expected = (TTY / "ttyUSB1" / "dev").read_text().strip()
  entry = PORT.lstat()
  if not stat.S_ISCHR(entry.st_mode) or expected != f"{os.major(entry.st_rdev)}:{os.minor(entry.st_rdev)}":
    return None, "wrong_device"
  fd = os.open(PORT, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_NOFOLLOW)
  try:
    if not os.path.samestat(os.fstat(fd), entry) or not nmea_device():
      raise OSError(errno.ENODEV, "NMEA changed")
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    # Count pre-existing input separately. It must never supply a first fix.
    for _ in range(32):
      data = read_available(fd)
      if data is None:
        return fd, "listening"
      if stream is not None and start is not None:
        stream.received(len(data), time.monotonic()-start, buffered=True)
    raise OSError(errno.EBUSY, "backlog")
  except BaseException:
    os.close(fd)
    raise


def connect(stream=None, start=None):
  try:
    return open_reader(stream, start)
  except OSError as exc:
    state = {errno.ENOENT: "no_port", errno.EACCES: "permission", errno.EPERM: "permission",
             errno.EBUSY: "busy", errno.EAGAIN: "busy"}.get(exc.errno, "open_error")
    return None, state


def follow_usage(obs, history, stream, opened, state):
  # The NMEA reader is already closed. If the first native solution had only
  # one of GPS/GLONASS, still record a late first use in this same session.
  keys = ("gps_used_s", "glo_used_s")
  used = history.last["used_fix"].split("/")
  if len(used) != 3 or "0" not in used[:2]:
    return
  pending = [key for key, count in zip(keys, used[:2], strict=True) if count == "0" and history.last[key] == "?"]
  while pending and time.monotonic()-obs.start < LIMIT and not DISABLE.exists():
    evidence = obs.evidence_snapshot
    if any(key in evidence and history.last[key] == "?" for key in (*pending, "gps_poly_s", "glo_poly_s")):
      history.save(obs, stream, opened, state)
      pending = [key for key in pending if history.last[key] == "?"]
    if pending:
      time.sleep(1.)


def monitor(obs):
  """Read immutable times from the observer. Never call into position handling."""
  if DISABLE.exists():
    return
  stream = Stream()
  # Observe only an already-loaded assistant in this process. Do not import
  # modem code, perform serial I/O or infer success from an old cache file.
  take = getattr(sys.modules.get("openpilot.system.qcomgpsd.xtra"), "take_startup_summary", None)
  history = History(obs.start, take() if take else None)
  fd, state = connect(stream, obs.start)
  opened = time.monotonic()-obs.start if fd is not None else None
  try:
    obs.log.info(f"EG25 NMEA: state={state} boot={obs.start:.1f}s")
    last_key = None
    check_disable = next_sample = 0.
    while True:
      now = time.monotonic()-obs.start
      if now >= check_disable:
        if DISABLE.exists():
          history.save(obs, stream, opened, "disabled")
          return
        check_disable = now + 2
      pending = False
      if fd is not None and now < LIMIT:
        try:
          pending = drain(fd, stream, obs.start)
          now = time.monotonic()-obs.start
          stream.listen_s = max(0., now-opened)
          state = stream.status(stream.listen_s)
        except OSError:
          state = "disconnected"
          os.close(fd)
          fd = None
      native = obs.first_valid_s
      done = native is not None and (fd is None or (stream.first is not None and now-max(native, stream.first) >= FOLLOW_UP))
      if done and fd is not None:
        state = "complete"
      elif now >= LIMIT and fd is not None:
        state = "timeout"
      # Keep counters in RAM. Checkpoint only milestones, once per minute, and at exit.
      evidence = getattr(obs, "evidence_snapshot", {})
      key = (state, stream.first_byte, stream.first_fresh, stream.claim_s, stream.gga, stream.rmc,
             obs.first_source1, obs.first_source2, native, first_track(obs), evidence.get("gps_used_s"), evidence.get("glo_used_s"))
      if last_key != key or now >= next_sample or done or now >= LIMIT:
        history.save(obs, stream, opened, state)
        fields = history.last
        obs.log.info(f"EG25 NMEA: state={state} receiver={now:.1f}s nmea_s={fields['nmea_s']} " +
                     f"gga_s={fields['gga_s']} rmc_s={fields['rmc_s']} gga_q={fields['gga_q']} gga_used={fields['gga_used']} " +
                     f"first1_s={fields['src1_s']} first2_s={fields['src2_s']} native_s={fields['diag_s']} " +
                     f"lead_s={fields['lead_s']} last_q={stream.last_quality} last_used={stream.last_used} "
                     + " ".join(f"{k}={fields[k]}" for k in METRICS))
        last_key = key
        if now >= next_sample:
          next_sample = now + 60
      if done or now >= LIMIT:
        break
      # Empty polls sleep too; even an endless backlog cannot monopolize this process.
      time.sleep(.5 if fd is None else .01 if pending else .05)
  finally:
    if fd is not None:
      os.close(fd)
  if native is not None:
    follow_usage(obs, history, stream, opened, state)
