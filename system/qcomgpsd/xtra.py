"""Optional Quectel EG25-G assistance. Runs in a background thread, never in the GPS or controls loop."""
import datetime as dt
import email.utils
import fcntl
import hashlib
import http.client
import io
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

CACHE = Path("/data/sunnypilot-gnss/xtra2.cache")
# Survives a timed restart, but not a reboot that may clear the modem's RAM.
SENT = Path("/dev/shm/eg25-xtra.sent")
DISABLE = Path("/data/disable_eg25_xtra")
PORT = "/dev/modem_at0"
LOCK = "/dev/shm/modem.lock"
RAM = "RAM:spxtra2.bin"
URLS = tuple(f"https://xtrapath{i}.izatcloud.net/xtra2.bin" for i in (1, 2, 3))
MAX_BYTES = 128 * 1024
HOUR = 3600
GPS_WEEK_CYCLE = 1024 * 7 * 24 * HOUR
CLOCK_TOLERANCE = 5
REFRESH = 18 * HOUR
MAX_AGE = 23 * HOUR


def valid_payload(data):
  # XTRA2 binary revision and big-endian total length. Do not send HTML, truncated
  # transfers or unrecognised future formats to the modem.
  return (8192 <= len(data) <= MAX_BYTES and data[:2] == b"\x01\x34"
          and int.from_bytes(data[11:15], "big") == len(data))


def parse_download(raw, now):
  header, separator, data = raw.partition(b"\r\n\r\n")
  status, _, fields = header.partition(b"\r\n")
  if not separator or status.split()[1:2] != [b"200"] or not valid_payload(data):
    raise ValueError("unexpected XTRA response")
  info = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
  if info.get_content_type() != "application/octet-stream" or int(info["Content-Length"]) != len(data):
    raise ValueError("bad XTRA type or length")
  server = email.utils.parsedate_to_datetime(info["Date"]).timestamp() + int(info.get("Age", "0"))
  modified = int(email.utils.parsedate_to_datetime(info["Last-Modified"]).timestamp())
  if abs(server - now) > CLOCK_TOLERANCE or not 0 <= now - modified < REFRESH:
    raise ValueError("clock or file not current")
  return modified, data


def download(url, iface="wlan0"):
  # Restrict the connection itself, even if the default route changes to LTE.
  # Do not use proxies, follow redirects, or disable certificate checks.
  result = subprocess.run(["curl", "-q", "-4", "-fsS", "--noproxy", "*", "--interface", iface,
                           "--connect-timeout", "4", "--max-time", "12", "--max-filesize", str(MAX_BYTES),
                           "--dump-header", "-", url], timeout=15, capture_output=True, check=True)
  return parse_download(result.stdout, time.time())


def save_cache(path, modified, data):
  if not valid_payload(data):
    raise ValueError("bad XTRA payload")
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  stamp = str(modified).encode()
  digest = hashlib.sha256(stamp + data).hexdigest().encode()
  with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
    try:
      tmp.write(stamp + b" " + digest + b"\n" + data)
      tmp.flush()
      os.fsync(tmp.fileno())
      os.replace(tmp.name, path)
    finally:
      Path(tmp.name).unlink(missing_ok=True)


def read_cache(path, now):
  try:
    with path.open("rb") as src:
      header = src.readline(96)
      data = src.read(MAX_BYTES + 1)
    stamp, digest = header.strip().split()
    if (0 <= now - int(stamp) < MAX_AGE and valid_payload(data)
        and hashlib.sha256(stamp + data).hexdigest().encode() == digest):
      return int(stamp), data
  except (OSError, ValueError, OverflowError):
    pass
  return None


def already_sent(digest):
  try:
    with SENT.open("rb") as src:
      return src.read(len(digest) + 1) == digest
  except FileNotFoundError:
    return False


def remember_sent(digest):
  # Only the binary fingerprint, not the mirror's modification time or any location.
  with tempfile.NamedTemporaryFile(dir=SENT.parent, delete=False) as tmp:
    try:
      tmp.write(digest)
      tmp.flush()
      os.replace(tmp.name, SENT)
    finally:
      Path(tmp.name).unlink(missing_ok=True)


def validity(lines, now):
  """Seconds left at trusted UTC 'now'. EG25 reports total minutes from the file epoch."""
  for line in lines:
    match = re.fullmatch(r'\+QGPSXTRADATA:\s*(\d+),\s*"([^"]+)"', line)
    if match:
      minutes = int(match[1])
      if not minutes:
        return 0
      start = dt.datetime.strptime(match[2], "%Y/%m/%d,%H:%M:%S").replace(tzinfo=dt.UTC).timestamp()
      if minutes > 10080 or start > now + CLOCK_TOLERANCE:
        raise ValueError("invalid XTRA window")
      duration = minutes * 60
      # Some EG25-G replies date this field one 10-bit GPS week cycle early.
      # Accept just one forward shift, only when its own validity window covers
      # the verified clock. Never change a GPS fix, system time or the raw reply.
      corrected = start + GPS_WEEK_CYCLE
      if start + duration <= now and corrected <= now < corrected + duration:
        start = corrected
      return max(0, start + duration - now)
  raise ValueError("unknown XTRA status")


def response(port, end="OK", timeout=0.6):
  lines = []
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    raw = port.read_until(b"\n", 256)
    line = raw.decode("ascii", "replace").strip()
    if line == end:
      return lines
    if line == "ERROR" or line.startswith("+CME ERROR"):
      raise ValueError("modem rejected command")
    if line:
      lines.append(line)
  raise TimeoutError("no modem reply")


def command(port, cmd):
  raw = (cmd + "\r").encode("ascii")
  if port.write(raw) != len(raw):
    raise OSError("short AT write")
  return response(port)


def upload(port, data):
  # The whole transaction holds the same lock as modem.py and qcomgpsd.
  # On an interrupted transfer let the modem's 2 s data mode timeout expire
  # before allowing another client to send AT commands to this port.
  cmd = f'AT+QFUPL="{RAM}",{len(data)},2\r'.encode("ascii")
  try:
    if port.write(cmd) != len(cmd):
      raise OSError("short QFUPL command")
    response(port, "CONNECT")
    if port.write(data) != len(data):
      raise OSError("short XTRA write")
    lines = response(port, timeout=1.)
  except OSError:
    time.sleep(2.2)
    raise
  checksum = 0
  padded = data + b"\0"
  for i in range(0, len(data), 2):
    checksum ^= (padded[i] << 8) | padded[i+1]
  for line in lines:
    match = re.fullmatch(r'\+QFUPL:\s*(\d+),\s*([0-9A-Fa-f]+)', line)
    if match and int(match[1]) == len(data) and int(match[2], 16) == checksum:
      return
  raise ValueError("bad XTRA upload confirmation")


def prepare(port, cached, ready):
  """Never stop/start GNSS, change XTRA enablement or touch another application's files."""
  modified, data = cached
  if not ready() or not 0 <= time.time() - modified < MAX_AGE or not valid_payload(data):
    return "skipped"
  if not any("EG25" in line for line in command(port, "AT+CGMM")):
    return "unsupported"
  if "+QGPS: 0" not in command(port, "AT+QGPS?"):
    return "active"
  if not any(re.match(r"\+QGPSXTRA:\s*1(?:,|$)", line) for line in command(port, "AT+QGPSXTRA?")):
    return "disabled"
  status = command(port, "AT+QGPSXTRADATA?")
  if not ready():
    return "skipped"
  remaining = validity(status, time.time())
  if remaining > 6 * HOUR:
    return "current"
  digest = hashlib.sha256(data).digest()
  if already_sent(digest):
    return "already sent"
  if not ready() or (remaining and time.time() - modified > REFRESH):
    return "skipped"
  try:
    command(port, f'AT+QFDEL="{RAM}"')  # only our own interrupted upload, if present
  except ValueError:
    pass
  if not ready():
    return "skipped"
  upload(port, data)
  try:
    if not ready() or not 0 <= time.time() - modified < MAX_AGE:
      return "skipped"
    utc = dt.datetime.fromtimestamp(time.time(), dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
    command(port, f'AT+QGPSXTRATIME=0,"{utc}",1,1,5000')
    if not ready():
      return "skipped"
    command(port, f'AT+QGPSXTRADATA="{RAM}"')
    # OK means accepted, not necessarily valid. Suppress duplicate submissions
    # even if the subsequent readback fails, but never call that success.
    remember_sent(digest)
    status = command(port, "AT+QGPSXTRADATA?")
    if not ready():
      return "skipped"
    if validity(status, time.time()) <= remaining:
      raise ValueError("no confirmed extension of XTRA validity")
    return "loaded"
  finally:
    command(port, f'AT+QFDEL="{RAM}"')


def load_modem(cached, ready):
  from serial import Serial
  with os.fdopen(os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o666), "r+") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not ready():
      return "skipped"
    with Serial(PORT, baudrate=115200, timeout=.15, write_timeout=1.) as port:
      port.reset_input_buffer()
      return prepare(port, cached, ready)


class Assistance:
  """Network and serial work stay off the clock publishing thread."""
  def __init__(self):
    self.verified_offset = None
    self.next_fetch = self.next_check = 0.
    self.was_offroad = False
    self.server = 0

  def confirm_time(self, utc):
    if abs(time.time() - utc) <= CLOCK_TOLERANCE:
      self.verified_offset = utc - time.monotonic()

  def clock_ok(self):
    # A date later than the OS build alone isn't proof of synchronization.
    if self.verified_offset is not None:
      return abs(time.time() - time.monotonic() - self.verified_offset) <= CLOCK_TOLERANCE
    if Path("/run/systemd/timesync/synchronized").exists():
      self.confirm_time(time.time())
      return True
    return False

  def tick(self, offroad, wifi, log):
    now = time.monotonic()
    parked = offroad()
    if parked and not self.was_offroad:
      self.next_check = 0.
    self.was_offroad = parked
    if now < self.next_fetch and (not parked or now < self.next_check):
      return
    cached = read_cache(CACHE, time.time())
    if not cached:
      self.next_check = now + 30
    if now >= self.next_fetch:
      self.next_fetch = now + 30
      if cached and time.time() - cached[0] < REFRESH and self.clock_ok():
        self.next_fetch = now + min(600, REFRESH - (time.time() - cached[0]))
      elif wifi():
        # Retry other official mirrors on later ticks; never downgrade to HTTP.
        url = URLS[self.server % len(URLS)]
        self.server += 1
        self.next_fetch = now + 300
        try:
          modified, data = download(url)
          self.confirm_time(time.time())  # parse_download verified the TLS Date against UTC
          if not cached or modified > cached[0]:
            save_cache(CACHE, modified, data)
            cached = modified, data
            self.next_check = 0.
            log.info("EG25 XTRA: cache updated")
        except Exception as e:
          log.warning(f"EG25 XTRA: download skipped ({type(e).__name__})")

    if cached and now >= self.next_check and self.clock_ok() and offroad():
      self.next_check = now + 60
      result = load_modem(cached, lambda: offroad() and self.clock_ok())
      if result in ("current", "loaded", "already sent", "disabled", "unsupported"):
        self.next_check = now + HOUR
      log.info(f"EG25 XTRA: {result}")

  def run(self):
    from openpilot.common.swaglog import cloudlog
    from openpilot.common.time_helpers import system_time_valid
    from openpilot.system.hardware.tici.hardware import get_default_route_iface

    def parked():
      return (Path("/data/params/d/IsOffroad").read_bytes().strip() == b"1" and not DISABLE.exists()
              and Path(PORT).exists() and system_time_valid())

    while True:
      try:
        if not DISABLE.exists() and system_time_valid():
          self.tick(parked, lambda: get_default_route_iface() == "wlan0", cloudlog)
      except Exception as e:
        cloudlog.warning(f"EG25 XTRA: maintenance deferred ({type(e).__name__})")
      time.sleep(10)
