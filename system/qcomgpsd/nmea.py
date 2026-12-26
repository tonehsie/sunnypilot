"""Passive EG25 USB NMEA diagnostics. No AT commands, tty configuration or publishers."""
import errno
import fcntl
import os
import re
import select
import stat
import time
from pathlib import Path

from openpilot.system.qcomgpsd.fix_history import History

PORT = Path("/dev/ttyUSB1")
TTY = Path("/sys/class/tty")
DISABLE = Path("/data/disable_eg25_nmea")
LIMIT = 1800.
MAX_LINE = 128


def coordinate(value, direction, limit):
  # Validate in memory only. Never return, log or store a position or raw sentence.
  width = 2 if limit == 90 else 3
  if direction not in (("N", "S") if width == 2 else ("E", "W")):
    return False
  if not re.fullmatch(r"[0-9]{4,5}(?:\.[0-9]+)?", value) or len(value.split(".")[0]) != width+2:
    return False
  deg, minutes = int(value[:width]), float(value[width:])
  return minutes < 60 and (deg < limit or (deg == limit and minutes == 0))


def sentence(line):
  """Return (kind, fix, GGA quality, GGA satellites used) or None. Strict checksum."""
  if len(line) > MAX_LINE or not line.startswith(b"$") or not re.fullmatch(rb"\*[0-9A-Fa-f]{2}", line[-3:]):
    return None
  checksum = 0
  for ch in line[1:-3]:
    if not 32 <= ch <= 126 or ch in (36, 42):
      return None
    checksum ^= ch
  if checksum != int(line[-2:], 16):
    return None
  f = line[1:-3].decode("ascii").split(",")
  if len(f) < 10 or not re.fullmatch(r"(?:GP|GN|GL|GA|GB|BD)(?:GGA|RMC)", f[0]):
    return None
  if not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9](?:\.[0-9]+)?", f[1]):
    return None
  if f[0].endswith("GGA"):
    if not re.fullmatch("[0-8]", f[6]) or not re.fullmatch("[0-9]{1,2}", f[7]):
      return None
    quality, count = int(f[6]), int(f[7])
    valid = (quality in (1, 2, 3, 4, 5) and count > 0 and coordinate(f[2], f[3], 90) and coordinate(f[4], f[5], 180))
    return "GGA", valid, quality, count
  if f[2] not in ("A", "V"):
    return None
  # Reject estimated, manual, simulated and invalid modes. Legacy RMC may omit mode.
  valid = (f[2] == "A" and (len(f) <= 12 or f[12] in ("A", "D", "F", "R", "P"))
           and coordinate(f[3], f[4], 90) and coordinate(f[5], f[6], 180))
  return "RMC", valid, None, None


class Stream:
  def __init__(self):
    self.tail = b""
    self.gga = self.rmc = self.quality = self.used = None
    self.last_quality = self.last_used = None
    self.seen = False

  def feed(self, data, elapsed):
    # Accept CR, LF and CRLF, including partial reads or several sentences in one read.
    parts = (self.tail + data.replace(b"\r", b"\n")).split(b"\n")
    last = parts.pop()
    self.tail = last if len(last) <= MAX_LINE else b""
    for line in parts:
      row = sentence(line)
      if row is None:
        continue
      self.seen = True
      kind, valid, quality, count = row
      if kind == "GGA":
        self.last_quality, self.last_used = quality, count
        if valid and self.gga is None:
          self.gga, self.quality, self.used = elapsed, quality, count
      elif valid and self.rmc is None:
        self.rmc = elapsed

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


def open_reader():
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
    # Drop queued bytes from before observation, without flushing or changing tty settings.
    for _ in range(32):
      if read_available(fd) is None:
        return fd, "listening"
    raise OSError(errno.EBUSY, "backlog")
  except BaseException:
    os.close(fd)
    raise


def connect():
  try:
    return open_reader()
  except OSError as exc:
    state = {errno.ENOENT: "no_port", errno.EACCES: "permission", errno.EPERM: "permission",
             errno.EBUSY: "busy", errno.EAGAIN: "busy"}.get(exc.errno, "open_error")
    return None, state


def monitor(obs):
  """Read immutable times from the observer. Never call into position handling."""
  if DISABLE.exists():
    return
  stream = Stream()
  history = History(obs.start)
  fd, state = connect()
  opened = time.monotonic()-obs.start if fd is not None else None
  try:
    obs.log.info(f"EG25 NMEA: state={state} boot={obs.start:.1f}s")
    last_sample = -60.
    last_save = None
    check_disable = 0.
    while True:
      now = time.monotonic()-obs.start
      if now >= check_disable:
        if DISABLE.exists():
          history.save(obs, stream, opened, "disabled")
          break
        check_disable = now + 2
      if now >= LIMIT:
        history.save(obs, stream, opened, "timeout" if fd is not None else state)
        break
      if fd is not None:
        try:
          data = read_available(fd)
          if data is not None:
            stream.feed(data, now)
            if stream.seen:
              state = "valid" if stream.first is not None else "searching"
        except OSError:
          state = "disconnected"
          os.close(fd)
          fd = None
        if not stream.seen and fd is not None and now-opened >= 30:
          # Some modules stay quiet until a solution is available. Keep listening.
          state = "no_nmea"
      native = obs.first_valid_s
      done = native is not None and (fd is None or (stream.first is not None and now-max(native, stream.first) >= 5))
      if done and fd is not None:
        state = "complete"
      history.save(obs, stream, opened, state)
      if last_save is not history.last or (stream.seen and now-last_sample >= 60):
        fields = history.last
        obs.log.info(f"EG25 NMEA: state={state} receiver={now:.1f}s nmea_s={fields['nmea_s']} "
                     f"gga_s={fields['gga_s']} rmc_s={fields['rmc_s']} gga_q={fields['gga_q']} gga_used={fields['gga_used']} "
                     f"first1_s={fields['src1_s']} first2_s={fields['src2_s']} native_s={fields['diag_s']} "
                     f"lead_s={fields['lead_s']} last_q={stream.last_quality} last_used={stream.last_used}")
        last_save = fields
        last_sample = now
      if done:
        break
      time.sleep(.1 if fd is not None else .5)
  finally:
    if fd is not None:
      os.close(fd)
