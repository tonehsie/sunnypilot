"""EG25-G assistance: background maintenance and one cache-only, pre-GNSS check."""
import datetime as dt
import email.utils
import fcntl
import hashlib
import http.client
import io
import os
import re
import select
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

from openpilot.common.serial import Serial
from openpilot.common.time_helpers import system_time_valid
from openpilot.system.qcomgpsd import time_floor
from openpilot.system.qcomgpsd.health import PENDING

CACHE = Path("/data/sunnypilot-gnss/xtra2.cache")
# Survives a timed restart, but not a reboot that may clear the modem's RAM.
SENT = Path("/dev/shm/eg25-xtra.sent")
DISABLE = Path("/data/disable_eg25_xtra")
OFFROAD = Path("/data/params/d/IsOffroad")
NTP_SYNC = Path("/run/systemd/timesync/synchronized")
CLOCK_REF = Path("/dev/shm/eg25-time.ref")
PORT = "/dev/modem_at0"
LOCK = "/dev/shm/modem.lock"
RAM = "RAM:spxtra2.bin"
URLS = tuple(f"https://xtrapath{i}.izatcloud.net/xtra2.bin" for i in (1, 2, 3))
MAX_BYTES = 128 * 1024
HOUR = 3600
GPS_WEEK_CYCLE = 1024 * 7 * 24 * HOUR
CLOCK_TOLERANCE = 5
CLOCK_MAX_RTT = 2.0
CLOCK_WRITE_OUT = (r"%{stderr}\nEG25_TIME %{http_code} %{time_namelookup} %{time_connect} " +
                   r"%{time_appconnect} %{time_total}\n")
REFRESH = 18 * HOUR
MAX_AGE = 23 * HOUR
RTC_MARGIN = 300  # Exclude both ends of confirmed windows during RTC/placeholder recovery.
# Parked worker only. Sample at ~1 s and ~2 s after the load ACK, then back off.
READBACK_DELAYS = (1, 1, 5, 15, 30, 60)
START_BUDGET = 1.5
HANDOFF_WAIT = .25  # At most one short status-query interval, inside START_BUDGET.
MIN_LOAD_WINDOW = .6  # Never shorten the previous response allowance for an in-flight load.
LOCK_DELAYS = (1, 2, 4, 8, 15)
RECEIPT_TTL = 180  # monotonic seconds, this boot only
TIME_ACK_TTL = 90  # one parked-to-start handoff, not a new source of UTC


def wall_time():
  """Unix time for UTC comparisons only. All I/O deadlines use monotonic time."""
  return time.time()  # noqa: TID251 - RTC and XTRA timestamps are absolute


def is_offroad():
  # Manager 1.0 writes only IsOffroad. Reject missing or malformed values.
  try:
    return OFFROAD.read_bytes() == b"1"
  except OSError:
    return False


def parked_for_clock():
  return is_offroad()


class ClockCheckError(ValueError):
  """A safe diagnostic, never a remote response or curl's raw error output."""


def clock_timings(stderr):
  # Keep curl's counters separate from the HTTP Date being verified.
  match = re.search(rb"(?m)^EG25_TIME (\d{3}) ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+)$", stderr)
  if not match:
    return ""
  code, dns, tcp, tls, total = (v.decode("ascii") for v in match.groups())
  return f" http={code} dns={dns}s tcp={tcp}s tls={tls}s total={total}s"


def network_utc(log=None, checking=None):
  """Two consistent HTTPS Date responses over Wi-Fi; never bypass TLS or trust a lone HTTP clock."""
  offsets = []
  for site, url in enumerate(URLS[:2], 1):
    begin = time.monotonic()
    try:
      result = subprocess.run(["curl", "-q", "-4", "-fsSI", "--noproxy", "*", "--interface", "wlan0",
                               "--connect-timeout", "2", "--max-time", "3", "-H", "Cache-Control: no-cache",
                               "--write-out", CLOCK_WRITE_OUT, url], timeout=4, capture_output=True, check=False)
    except (subprocess.TimeoutExpired, OSError) as e:
      reason = "python_timeout" if isinstance(e, subprocess.TimeoutExpired) else f"errno={e.errno}"
      raise ClockCheckError(f"site={site} {reason} elapsed={time.monotonic()-begin:.3f}s") from e
    end = time.monotonic()
    detail = f"site={site} curl={result.returncode} elapsed={end-begin:.3f}s" + clock_timings(result.stderr)
    if result.returncode:
      raise ClockCheckError(detail)
    # More time to finish the request does not increase the accepted clock uncertainty.
    if end - begin > CLOCK_MAX_RTT:
      raise ClockCheckError(f"{detail} rejected=slow")
    status, _, fields = result.stdout.partition(b"\r\n")
    try:
      info = http.client.parse_headers(io.BytesIO(fields))
      age = int(info.get("Age", "0"))
    except (ValueError, http.client.HTTPException) as e:
      raise ClockCheckError(f"{detail} rejected=headers") from e
    if status.split()[1:2] != [b"200"] or len(info.get_all("Date", [])) != 1 or age != 0:
      raise ClockCheckError(f"{detail} rejected=headers")
    try:
      stamp = email.utils.parsedate_to_datetime(info["Date"])
    except (ValueError, TypeError, OverflowError) as e:
      raise ClockCheckError(f"{detail} rejected=date") from e
    if stamp.utcoffset() != dt.timedelta() or not time_floor.in_range(stamp.timestamp()):
      raise ClockCheckError(f"{detail} rejected=date")
    offsets.append(stamp.timestamp() - end)
    if site == 1 and checking is not None:
      # A scheduling signal only. Never publish an unconfirmed Date as UTC.
      try:
        time_floor._write_record(checking, str(end).encode())
      except OSError:
        pass
    if log is not None:
      log.info(f"EG25 clock: {detail}")
  if abs(offsets[0] - offsets[1]) > 2:
    raise ClockCheckError("rejected=sites_disagree")
  return offsets[-1] + time.monotonic()


def remember_clock(utc):
  now = time.monotonic()
  with tempfile.NamedTemporaryFile(dir=CLOCK_REF.parent, delete=False) as tmp:
    try:
      tmp.write(f"{now} {utc}".encode())
      tmp.flush()
      os.replace(tmp.name, CLOCK_REF)
    finally:
      Path(tmp.name).unlink(missing_ok=True)


def startup_clock():
  if system_time_valid() and NTP_SYNC.exists():
    return wall_time
  try:
    with os.fdopen(os.open(CLOCK_REF, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
      if os.fstat(src.fileno()).st_uid != os.geteuid():
        return None
      stamp, utc = map(float, src.read(80).split())
    if 0 <= time.monotonic() - stamp < 120 and time_floor.in_range(utc):
      if system_time_valid() and not time_floor.pending() and abs(wall_time() - (utc + time.monotonic() - stamp)) > CLOCK_TOLERANCE:
        return None
      return lambda: utc + (time.monotonic() - stamp)
  except (OSError, ValueError):
    pass
  return None


class XtraError(ValueError):
  """Only explicit diagnostics, never raw AT responses, file contents or headers."""


class ModemRejected(XtraError):
  """A terminal ERROR or +CME ERROR, distinct from a missing acknowledgement."""


class RamCollision(ModemRejected):
  """QFUPL reported an existing file before the modem entered data mode."""


def diagnostic(exc):
  if isinstance(exc, TimeoutError) and hasattr(exc, "at_stage"):
    return f"TimeoutError stage={exc.at_stage} elapsed_ms={exc.at_ms}"
  if isinstance(exc, XtraError):
    return f"ValueError: {exc}"
  if isinstance(exc, subprocess.CalledProcessError):
    return f"curl={exc.returncode}"
  trace = exc.__traceback__
  while trace is not None and trace.tb_next is not None and trace.tb_next.tb_frame.f_code.co_filename == __file__:
    trace = trace.tb_next
  where = f" at {trace.tb_frame.f_code.co_name}:{trace.tb_lineno}" if trace else ""
  return f"{type(exc).__name__}{where}"


def valid_payload(data):
  # XTRA2 binary revision and big-endian total length. Do not send HTML, truncated
  # transfers or unrecognised future formats to the modem.
  return (8192 <= len(data) <= MAX_BYTES and data[:2] == b"\x01\x34"
          and int.from_bytes(data[11:15], "big") == len(data))


def parse_download(raw, now):
  header, separator, data = raw.partition(b"\r\n\r\n")
  status, _, fields = header.partition(b"\r\n")
  if not separator or status.split()[1:2] != [b"200"] or not valid_payload(data):
    raise XtraError("download: unexpected HTTP status or payload")
  info = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
  if info.get_content_type() != "application/octet-stream" or int(info["Content-Length"]) != len(data):
    raise XtraError("download: bad XTRA type or length")
  date, updated = (email.utils.parsedate_to_datetime(info[k]) for k in ("Date", "Last-Modified"))
  if date.utcoffset() != dt.timedelta() or updated.utcoffset() != dt.timedelta():
    raise XtraError("download: expected UTC timestamps")
  server = date.timestamp() + int(info.get("Age", "0"))
  modified = int(updated.timestamp())
  if abs(server - now) > CLOCK_TOLERANCE or not 0 <= now - modified < REFRESH:
    raise XtraError("download: clock or file not current")
  return modified, data


def download(url, iface="wlan0", *, clock=None):
  # Restrict the connection itself, even if the default route changes to LTE.
  # Do not use proxies, follow redirects, or disable certificate checks.
  result = subprocess.run(["curl", "-q", "-4", "-fsS", "--noproxy", "*", "--interface", iface,
                           "--connect-timeout", "4", "--max-time", "12", "--max-filesize", str(MAX_BYTES),
                           "--dump-header", "-", url], timeout=15, capture_output=True, check=True)
  return parse_download(result.stdout, (clock or wall_time)())


def save_cache(path, modified, data):
  _write_cache(path, str(modified).encode(), data)


def _write_cache(path, stamp, data):
  if not valid_payload(data):
    raise XtraError("cache: bad XTRA payload")
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  digest = hashlib.sha256(stamp + data).hexdigest().encode()
  with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
    try:
      tmp.write(stamp + b" " + digest + b"\n" + data)
      tmp.flush()
      os.fsync(tmp.fileno())
      os.replace(tmp.name, path)
    finally:
      Path(tmp.name).unlink(missing_ok=True)


def _read_cache(path):
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
  try:
    meta = os.fstat(fd)
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
      raise ValueError("unsafe XTRA cache")
    with os.fdopen(fd, "rb", closefd=False) as src:
      header = src.readline(192)
      data = src.read(MAX_BYTES + 1)
  finally:
    os.close(fd)
  stamp, digest = header.rstrip(b"\n").split()
  if not header.endswith(b"\n") or not valid_payload(data) or hashlib.sha256(stamp + data).hexdigest().encode() != digest:
    raise ValueError("invalid XTRA cache")
  return stamp, data


def read_cache(path, now):
  try:
    stamp, data = _read_cache(path)
    if 0 <= now - int(stamp) < MAX_AGE:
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


class Window(NamedTuple):
  start: int
  end: int

  def remaining(self, now):
    return max(0, self.end - now) if self.end else 0


# The EG25-G can report a full seven days against a reset clock. Only this
# exact observed pair is eligible for replay; normal zero-minute replies
# and all other expired or malformed windows remain distinct.
EMPTY = Window(0, 0)
_EPOCH_START = int(dt.datetime(1980, 1, 5, 19, tzinfo=dt.UTC).timestamp())
PLACEHOLDER = Window(_EPOCH_START, _EPOCH_START + 10080 * 60)


def epoch_status(window):
  if window == PLACEHOLDER:
    return "placeholder_1980"
  if window and window.start and dt.datetime.fromtimestamp(window.start, dt.UTC).year == 1980:
    return "unknown_1980"
  return None


class Confirmed(NamedTuple):
  modified: int
  data: bytes
  window: Window

  def usable(self, now, margin=0):
    start, end = self.window
    return (0 < end - start <= 7 * 86400 and 0 < self.modified <= now
            and start + margin <= now < end - margin)


def _confirmed_record():
  try:
    stamp, data = _read_cache(CACHE.with_suffix(".confirmed"))
    version, modified, start, end = stamp.split(b":")
    if version == b"v1":
      return Confirmed(int(modified), data, Window(int(start), int(end)))
  except (OSError, ValueError, OverflowError):
    pass
  return None


def read_confirmed(now, margin=0):
  record = _confirmed_record()
  return record if record and record.usable(now, margin) else None


class Receipt(NamedTuple):
  """Same-boot acknowledgement, never an input to best_cache or an upload."""
  data: bytes
  modified: int
  baseline: int
  replay: int
  utc: int
  sent_ms: int
  step: int = 0
  due_ms: int = 0
  port_ino: int = 0  # only set for a stopped, parked transfer
  time_ms: int = 0  # conservative start of time command, distinct from file ACK

  def current(self):
    age = time.monotonic() - self.sent_ms / 1000
    return (0 <= age < RECEIPT_TTL and 0 <= self.step < len(READBACK_DELAYS)
            and self.replay in (0, 1) and already_sent(hashlib.sha256(self.data).digest()))

  def schedule(self, log, *, backoff=False):
    # All changes to the receipt are made under the same nonblocking modem lock.
    delay = max(READBACK_DELAYS[self.step], 5 if backoff else 0)
    due = int((time.monotonic() + delay) * 1000)
    fields = self._replace(due_ms=due)[1:]
    header = ("v2:" + ":".join(map(str, fields))).encode()
    _write_cache(SENT.with_suffix(".pending"), header, self.data)
    if log is not None:
      log.info(f"EG25 XTRA: pending readback step={self.step+1} delay_s={delay}")


def pending_receipt(*, recent=False):
  try:
    head, data = _read_cache(SENT.with_suffix(".recent" if recent else ".pending"))
    version, *values = head.split(b":")
    if (version, len(values)) in ((b"v1", 7), (b"v2", 9)):
      item = Receipt(data, *map(int, values))
      if recent and (item.step != 0 or item.port_ino <= 0 or not 0 < item.time_ms <= item.sent_ms):
        return None
      if item.current() and item.sent_ms <= item.due_ms <= item.sent_ms + RECEIPT_TTL * 1000:
        return item
  except (OSError, ValueError, OverflowError):
    pass
  return None


def port_inode(port):
  # A re-enumeration can reuse the device number, but recreates the tty node.
  try:
    info = os.fstat(port.fd)
    return info.st_ino if stat.S_ISCHR(info.st_mode) else 0
  except (AttributeError, OSError, TypeError, ValueError):
    return 0


def take_recent_ack():
  # Consume even on mismatched status. Never use an old ACK twice.
  try:
    item = pending_receipt(recent=True)
    SENT.with_suffix(".recent").unlink(missing_ok=True)
    return item
  except OSError:
    return None


def confirm_cache(record, now, log):
  # Only an upload and a matching session's readback with trusted UTC can
  # establish a persistent window. A status-only query proves no file identity.
  if not record.usable(now):
    return False
  old = _confirmed_record()
  if old and old.data == record.data:
    return old.usable(now) and old.window == record.window
  if old and old.usable(now) and old.window.end >= record.window.end:
    return False
  stamp = f"v1:{record.modified}:{record.window.start}:{record.window.end}".encode()
  try:
    _write_cache(CACHE.with_suffix(".confirmed"), stamp, record.data)
  except (OSError, ValueError) as exc:
    if log is not None:
      log.warning(f"EG25 XTRA: confirmed cache unavailable ({diagnostic(exc)})")
    return False
  if log is not None:
    expires = dt.datetime.fromtimestamp(record.window.end, dt.UTC).isoformat()
    log.info(f"EG25 XTRA: cache confirmed expires={expires}")
  return True


def best_cache(now, *, starting=False):
  proven = _confirmed_record()
  if starting and proven and proven.usable(now):
    return proven
  fresh = read_cache(CACHE, now)
  if proven:
    if fresh and fresh[1] == proven.data:
      # A newer mirror timestamp cannot renew the same expired binary.
      return proven if proven.usable(now) else None
    if proven.usable(now) and (not fresh or fresh[0] <= proven.modified):
      return proven
  return fresh


def daily_refresh(window, modified, data, now):
  # Parked only. An unrecognised receiver window, a changed timestamp on
  # identical bytes or an unconfirmed previous transfer cannot authorise
  # replacing still-current assistance early.
  if not 0 <= now - modified < REFRESH:
    return False
  old = read_confirmed(now)
  # No window is supplied for scheduling only. prepare() always checks a
  # fresh status reply under the lock before authorising the transfer.
  return (old is not None and (window is None or old.window == window)
          and now - max(old.window.start, old.modified) >= 24 * HOUR
          and modified > old.modified and old.data != data
          and (not SENT.exists() or already_sent(hashlib.sha256(old.data).digest())))


def validity(lines, now, *, log=None, phase="prestart"):
  window = decode_window(lines, now, log=log, phase=phase)
  return window.remaining(now) if window is not None else None


def decode_window(lines, now, *, log=None, phase="prestart"):
  """Minutes are a total duration, not a countdown. Preserve the absolute bounds."""
  lines = [line for line in lines if line.startswith("+QGPSXTRADATA:")]
  if len(lines) > 1:
    raise XtraError("QGPSXTRADATA: conflicting status lines")
  for line in lines:
    match = re.fullmatch(r'\+QGPSXTRADATA:\s*(\d+),\s*"([^"]+)"', line)
    if match:
      minutes = int(match[1])
      if not minutes:
        if log is not None:
          log.info(f"EG25 XTRA: {phase} window=empty remaining_s=0")
        return EMPTY
      try:
        start = dt.datetime.strptime(match[2], "%Y/%m/%d,%H:%M:%S").replace(tzinfo=dt.UTC).timestamp()
      except (ValueError, OverflowError, OSError) as e:
        raise XtraError("QGPSXTRADATA: invalid timestamp") from e
      if minutes > 10080:
        raise XtraError(f"QGPSXTRADATA: invalid XTRA window minutes={minutes}")
      kind = epoch_status(Window(int(start), int(start) + minutes * 60))
      if kind and log is not None:
        log.info(f"EG25 XTRA: {phase} window={kind} window_min={minutes}")
      if now is None:
        if log is not None:
          log.info(f"EG25 XTRA: {phase} modem_start={dt.datetime.fromtimestamp(start, dt.UTC).isoformat()} " +
                   f"window_min={minutes} remaining_s=unknown (no verified UTC)")
        return None
      if start > now + CLOCK_TOLERANCE:
        raise XtraError(f"QGPSXTRADATA: invalid XTRA window minutes={minutes} start_delta={start-now:.0f}s")
      duration = minutes * 60
      # Some EG25-G replies date this field one 10-bit GPS week cycle early.
      # Accept just one forward shift, only when its own validity window covers
      # the reference time. Replays must also match the stored UTC bounds.
      corrected = start + GPS_WEEK_CYCLE
      if not kind and start + duration <= now and corrected <= now < corrected + duration:
        start = corrected
      remaining = max(0, start + duration - now)
      if log is not None:
        expires = dt.datetime.fromtimestamp(start + duration, dt.UTC)
        log.info(f"EG25 XTRA: {phase} expires={expires.isoformat()} window_min={minutes} " +
                 f"remaining_s={int(remaining)} week_rollover={start == corrected}")
      return Window(int(start), int(start + duration))
  raise XtraError("QGPSXTRADATA: unknown status format")


def response(port, end="OK", timeout=0.6, operation="QFUPL"):
  lines = []
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    raw = port.readline()
    line = raw.decode("ascii", "replace").strip()
    if line == end:
      return lines
    if line == "ERROR" or line.startswith("+CME ERROR"):
      code = re.fullmatch(r"\+CME ERROR:\s*(\d{1,6})", line)
      if operation == "QFUPL" and end == "CONNECT" and code and code[1] == "407":
        raise RamCollision("QFUPL: modem rejected command CME=407")
      reason = f" CME={code[1]}" if code else ""
      raise ModemRejected(f"{operation}: modem rejected command{reason}")
    if line:
      lines.append(line)
  raise TimeoutError("no modem reply")


def command(port, cmd, timeout=0.6, *, stage=None):
  raw = (cmd + "\r").encode("ascii")
  operation = cmd.partition("=")[0]
  start = time.monotonic()
  try:
    if port.write(raw) != len(raw):
      raise OSError("short AT write")
    return response(port, timeout=timeout, operation=operation)
  except TimeoutError as exc:
    # Only control-plane labels, never parameters, replies or file contents.
    exc.at_stage = stage or {"AT+CGMM": "model", "AT+QGPS?": "gps_state", "AT+QGPSXTRA?": "xtra_state",
                             "AT+QGPSXTRADATA?": "window", "AT+QGPSXTRATIME": "time",
                             "AT+QGPSXTRADATA": "load"}.get(operation, "unknown")
    exc.at_ms = round((time.monotonic() - start) * 1000)
    raise


def read_window(port, clock, ready, log, phase, *, timeout=.6, samples=None):
  """Initial status probe only, never for post-upload confirmation."""
  for attempt in (1, 2):
    if not ready():
      return None
    try:
      lines = command(port, "AT+QGPSXTRADATA?", timeout=timeout if attempt == 1 else .25)
    except ModemRejected:
      if attempt == 2:
        raise
      reason = "rejected"
    else:
      if not ready():
        return None
      now = clock()
      window = decode_window(lines, now, log=log, phase=phase)
      remaining = window.remaining(now) if window is not None else None
      if samples is not None and remaining == 0:
        samples.append(window)
      if attempt == 2 or remaining is None or remaining > 0:
        return window
      reason = epoch_status(window) or "empty"
    if not ready():
      return None
    if log is not None:
      log.info(f"EG25 XTRA: {phase} query_retry=1 reason={reason}")
    if reason == "rejected" and phase in ("offroad", "recovery"):
      time.sleep(.05)


def upload(port, data, *, ack_timeout=1.):
  # The whole transaction holds the same lock as modem.py and qcomgpsd.
  # On an interrupted transfer let the modem's 2 s data mode timeout expire
  # before allowing another client to send AT commands to this port.
  cmd = f'AT+QFUPL="{RAM}",{len(data)},2\r'.encode("ascii")
  start = time.monotonic()
  stage = "upload_connect"
  try:
    if port.write(cmd) != len(cmd):
      raise OSError("short QFUPL command")
    response(port, "CONNECT")
    stage = "upload_data"
    if port.write(data) != len(data):
      raise OSError("short XTRA write")
    stage = "upload_ack"
    lines = response(port, timeout=ack_timeout)
  except OSError as exc:
    if isinstance(exc, TimeoutError):
      exc.at_stage = stage
      exc.at_ms = round((time.monotonic() - start) * 1000)
    time.sleep(2.2)
    raise
  checksum = 0
  padded = data + b"\0"
  for i in range(0, len(data), 2):
    checksum ^= (padded[i] << 8) | padded[i+1]
  acks = [s for s in lines if s.startswith("+QFUPL:")]
  match = re.fullmatch(r'\+QFUPL:\s*(\d+),\s*([0-9A-Fa-f]+)', acks[0]) if len(acks) == 1 else None
  if not match or int(match[1]) != len(data) or int(match[2], 16) != checksum:
    raise XtraError("bad XTRA upload confirmation (QFUPL)")


def receiver_stopped(port, ready):
  if not ready():
    return False
  # Ambiguous/missing replies are not permission to write.
  states = [line for line in command(port, "AT+QGPS?", timeout=.2) if line.startswith("+QGPS:")]
  return states == ["+QGPS: 0"] and ready()


def modem_gate(port, ready):
  """All assistance writes pass this gate while holding the modem lock."""
  if not ready():
    return "skipped"
  if not any("EG25" in line for line in command(port, "AT+CGMM", timeout=.2)):
    return "unsupported"
  if not receiver_stopped(port, ready):
    return "active" if ready() else "skipped"
  states = [line for line in command(port, "AT+QGPSXTRA?", timeout=.2) if line.startswith("+QGPSXTRA:")]
  if len(states) != 1 or not re.match(r"\+QGPSXTRA:\s*1(?:,|$)", states[0]):
    return "disabled"
  return None if ready() else "skipped"


class TimeInjection:
  """One time-command budget shared by preload and the pre-QGPS start path."""
  def __init__(self, log, phase):
    self.log = log
    self.phase = phase
    self.attempts = 0
    self.write_started = False
    self.ack = "not_sent"
    self.xtra = "skipped"
    self.reason = "not_checked"
    self.age_h = None
    self.deadline = float("inf")  # Replaced by the shared budget for a native start.
    self.time_ack_ms = self.upload_ms = self.load_ack_ms = self.readback_ms = "?"

  def window_age(self, window, now):
    if window.start <= now < window.end:
      self.age_h = f"{(now-window.start)/HOUR:.1f}"

  def decision(self, state, reason):
    self.xtra, self.reason = state, reason
    if self.log is not None:
      self.log.info(f"EG25 XTRA: {self.phase} xtra={state} reason={reason}")

  def record(self, result):
    self.ack = result.split()[0]
    if self.log is not None:
      self.log.info(f"EG25 XTRA: {self.phase} time_inject={result} attempts={self.attempts} boot={time.monotonic():.1f}s")

  def send(self, port, clock, ready, uncertainty=5000, *, rtc_hint=False):
    if self.attempts:
      return False
    while self.attempts < 2:
      if not receiver_stopped(port, ready):
        self.record("skipped")
        return False
      utc = dt.datetime.fromtimestamp(clock(), dt.UTC).strftime("%Y/%m/%d,%H:%M:%S")
      self.attempts += 1
      self.write_started = True
      try:
        # Consume before sending, including on lost ACK or daemon restart.
        if rtc_hint:
          time_floor.PROVISIONAL.with_suffix(".hint-used").touch(mode=0o600, exist_ok=False)
        force = 0 if rtc_hint else 1
        sent = time.monotonic()
        command(port, f'AT+QGPSXTRATIME=0,"{utc}",1,{force},{uncertainty}', timeout=.4)
      except ModemRejected as exc:
        self.record(f"rejected {exc}")
        if rtc_hint or self.attempts == 2 or not ready():
          raise
        time.sleep(.1)
      except OSError as exc:
        # Unknown delivery: a late OK could otherwise acknowledge the wrong write.
        self.record(f"unconfirmed error={type(exc).__name__}")
        raise
      else:
        self.time_ack_ms = round((time.monotonic() - sent) * 1000)
        self.record("OK")
        return True
    return False


def prepare(port, cached, ready, *, clock=None, recover=False, log=None, phase="prestart", injection=None,
            rtc_hint=False, starting=False):
  """Never stop/start GNSS, change XTRA enablement or touch another application's files."""
  clock = clock or wall_time
  injection = injection or TimeInjection(log, phase)
  if rtc_hint:
    # Generic preload requires verified UTC. Only Startup.hint_replay may
    # reuse an existing proof after a non-forcing time ACK and two empty replies.
    injection.decision("skipped", "rtc_defer_offroad")
    return "skipped"
  if not ready() or (cached is None and not recover):
    injection.decision("skipped", "not_ready" if cached else "no_cache")
    return "skipped"
  recent = take_recent_ack() if starting else None
  epoch = False
  daily_window = None
  proof = isinstance(cached, Confirmed)
  modified, data = cached[:2] if cached is not None else (0, b"")

  def usable():
    if proof:
      return cached.usable(clock(), RTC_MARGIN if epoch else 0)
    if daily_window is not None:
      return daily_refresh(daily_window, modified, data, clock()) and ready()
    return 0 <= clock() - modified < MAX_AGE

  if cached is not None and (not usable() or not valid_payload(data)):
    injection.decision("skipped", "invalid_cache")
    return "skipped"
  blocked = modem_gate(port, ready)
  if blocked:
    injection.decision("skipped", blocked)
    return blocked
  # Never pool samples across the unverified probe, retries of the whole
  # startup path, or different time sources. Only zero-remaining replies count.
  samples = []
  status = read_window(port, clock, ready, log, phase, samples=samples)
  if status is None or not ready():
    injection.decision("skipped", "not_ready")
    return "skipped"
  remaining = status.remaining(clock())
  epoch = any(epoch_status(w) for w in samples)
  if epoch and not remaining:
    reason = None
    if samples != [PLACEHOLDER, PLACEHOLDER]:
      reason = "epoch_not_paired"
    else:
      # Parked maintenance may have selected a newer, unconfirmed download.
      # Never use that file to overwrite a nonempty, ambiguous modem window.
      proven = read_confirmed(clock(), RTC_MARGIN)
      if proven is None or not valid_payload(proven.data):
        reason = "no_confirmed_cache"
      else:
        cached, proof = proven, True
        modified, data = proven.modified, proven.data
    if reason:
      injection.decision("skipped", reason)
      if (starting or recover) and injection.send(port, clock, ready):
        return "time refreshed" if recover else "time only"
      return "skipped"
  digest = hashlib.sha256(data).digest()
  # Startup never refreshes valid assistance. Only routine parked maintenance
  # may advance the usual six-hour renewal for a verified, day-old file.
  current = remaining > 6 * HOUR or ((starting or proof or epoch) and remaining > 0)
  daily = (phase == "offroad" and not starting and not recover and not proof and not samples
           and remaining > 6 * HOUR and daily_refresh(status, modified, data, clock()))
  if daily:
    current = False
    daily_window = status
  # An epoch reply can also be a delayed readback of a different file.
  # Never follow an ACK in the same boot with a speculative fallback.
  sent = not current and cached is not None and (SENT.exists() if epoch else already_sent(digest))
  pending = pending_receipt() is not None
  if current:
    injection.window_age(status, clock())
    injection.decision("current", "receiver_valid")
  elif pending:
    injection.decision("pending", "await_readback")
  elif sent:
    injection.decision("skipped", "already_sent")
  if starting and (current or sent or pending):
    # Only the verified-UTC, confirmed-cache branch can reach this handoff.
    # A time-only hint, timeout, stale UTC, different file, window or USB
    # session all retain the normal verified time injection.
    if (recent and current and not pending and proof and not samples
        and recent.port_ino == port_inode(port) and cached == Confirmed(recent.modified, recent.data, status)):
      now = time.monotonic()
      elapsed = now - recent.sent_ms / 1000
      if now - recent.time_ms / 1000 <= TIME_ACK_TTL and abs(clock() - recent.utc - elapsed) <= 1 and ready():
        injection.record("recent")
        return "current"
    if not injection.send(port, clock, ready):
      return "skipped"
    return "time only" if pending and not current else ("current" if current else "already sent")
  if pending:
    return "pending"
  if recover and (cached is None or current or sent):
    # Normal manager shutdown has already stopped the receiver. Do not reset
    # it, discard almanacs or force a duplicate file upload.
    if not ready():
      return "skipped"
    return "time refreshed" if injection.send(port, clock, ready) else "skipped"
  if current:
    return "current"
  if sent:
    return "already sent"
  if not usable() or (remaining and clock() - modified > REFRESH) or not ready():
    injection.decision("skipped", "cache_or_receiver_guard")
    return "skipped"
  replay_reason = "paired_1980" if epoch else ("empty" if not status.end else "refresh")
  if daily:
    replay_reason = "daily_refresh"
  injection.decision("replay" if proof else "upload", replay_reason)
  return _transfer(port, cached, status, ready, clock, usable, injection, starting=starting)


def _transfer(port, cached, status, ready, clock, usable, injection, *, starting, hint=None):
  """Shared checked RAM transfer; only verified UTC can create a cache proof."""
  phase, log, replay_reason = injection.phase, injection.log, injection.reason
  proof = isinstance(cached, Confirmed)
  modified, data = cached[:2]
  if hint and not (starting and proof and status == EMPTY and injection.ack == "OK" and injection.attempts == 1):
    return "skipped"
  if not ready() or not usable():
    return "skipped"
  # Time is useful on its own. Never leave it behind a data-mode transfer
  # whose outcome may be unknown. Provisional paths already have an ACK.
  time_ms = int(time.monotonic() * 1000)
  if not hint:
    if not injection.send(port, clock, ready):
      return "skipped"
    if not ready() or not usable():
      return "skipped"
    if injection.deadline - time.monotonic() < MIN_LOAD_WINDOW:
      injection.decision("time_only", "load_budget")
      return "time only"
    # A time correction can expose a previously hidden valid window.
    lines = command(port, "AT+QGPSXTRADATA?", timeout=.2, stage="post_time_window")
    if not ready():
      return "skipped"
    after = decode_window(lines, clock())
    if after != status:
      if after.remaining(clock()):
        injection.window_age(after, clock())
        injection.decision("current", "valid_after_time")
        return "current"
      injection.decision("time_only", "window_changed")
      return "time only"
    if not receiver_stopped(port, ready) or not usable():
      return "skipped"
  if injection.deadline - time.monotonic() < MIN_LOAD_WINDOW:
    injection.decision("time_only", "load_budget")
    return "time only"
  begin = time.monotonic()
  try:
    # More room for the file reply only during stopped maintenance, never
    # extend the prestart timeout or retry after an ambiguous delivery.
    upload(port, data, ack_timeout=2. if not starting and phase in ("offroad", "recovery") else 1.)
  except RamCollision:
    # Only an explicit file-exists response before CONNECT permits cleanup.
    # Defer any new transfer to the next parked maintenance interval.
    if not starting and phase in ("offroad", "recovery") and receiver_stopped(port, ready):
      command(port, f'AT+QFDEL="{RAM}"', stage="collision_cleanup")
      return "ram cleared"
    raise
  cleanup = True
  try:
    injection.upload_ms = round((time.monotonic() - begin) * 1000)
    if not ready() or not usable():
      return "skipped"
    if not receiver_stopped(port, ready) or not usable():
      return "skipped"
    # EG25 GNSS application note §2.12: 1 s maximum response time, NOT
    # a minimum settling delay. Recheck the budget after RAM and time ACKs.
    begin = time.monotonic()
    timeout = min(1., injection.deadline - begin)
    if timeout < MIN_LOAD_WINDOW:
      injection.decision("time_only", "load_budget")
      return "time only"
    command(port, f'AT+QGPSXTRADATA="{RAM}"', timeout=timeout)
    acknowledged = time.monotonic()
    injection.load_ack_ms = round((acknowledged - begin) * 1000)
    # OK means accepted, not necessarily valid. Suppress duplicate submissions
    # even if the subsequent readback fails, but never call that success.
    injection.xtra = "pending"
    remember_sent(hashlib.sha256(data).digest())
    receipt = Receipt(data, modified, status.end, int(proof), int(clock()), int(acknowledged*1000),
                      port_ino=port_inode(port) if phase == "offroad" else 0, time_ms=time_ms)
    if phase in ("offroad", "recovery"):
      receipt.schedule(log)
      if log is not None:
        log.info(f"EG25 XTRA: {phase} time_ack_ms={injection.time_ack_ms} upload_ms={injection.upload_ms} load_ack_ms={injection.load_ack_ms}")
      return "pending"
    # The native start never sleeps for delayed readbacks. At most one
    # immediate query here; leave any further confirmation to parked timed.
    try:
      if not ready() or injection.deadline - time.monotonic() < .25:
        receipt.schedule(log)
        injection.reason = "readback_deferred"
        return "pending"
      lines = command(port, "AT+QGPSXTRADATA?", timeout=.25, stage="readback")
      received = time.monotonic()
      if not ready():
        receipt.schedule(log)
        return "skipped"
      confirmed = decode_window(lines, clock(), log=log, phase=f"{phase} readback")
      if confirmed.end <= max(status.end, clock()):
        raise XtraError("no confirmed extension of XTRA validity (QGPSXTRADATA readback)")
    except (OSError, ValueError) as exc:
      receipt.schedule(log, backoff=isinstance(exc, OSError))
      raise
    if proof and confirmed != cached.window:
      injection.decision("failed", "window_mismatch")
      raise XtraError("QGPSXTRADATA readback differs from confirmed cache")
    injection.readback_ms = round((received - acknowledged) * 1000)
    if not proof:
      confirm_cache(Confirmed(modified, data, confirmed), clock(), log)
    injection.window_age(confirmed, clock())
    result = f"{hint}_reloaded" if hint else "reloaded" if proof else "loaded"
    injection.decision(result, replay_reason)
    return "loaded"
  except OSError:
    # A late reply could acknowledge the wrong command. No further optional
    # AT transaction on this connection; parked maintenance can clean up.
    cleanup = False
    raise
  finally:
    if cleanup:
      command(port, f'AT+QFDEL="{RAM}"', stage="cleanup")


def verify_receipt(port, item, ready, log):
  """Read-only modem transaction. No upload, time command, reset or lock wait."""
  if not ready() or pending_receipt() != item:
    return "skipped"
  prompt_retry = False
  try:
    blocked = modem_gate(port, ready)
    if blocked:
      return blocked
    lines = command(port, "AT+QGPSXTRADATA?", timeout=.25, stage="deferred_readback")
    age_ms = round(time.monotonic() * 1000) - item.sent_ms
    if not ready():
      return "skipped"
    now = wall_time()
    window = decode_window(lines, now, log=log, phase="deferred readback")
    if item.port_ino and item.port_ino != port_inode(port):
      reason = "modem_session_changed"
    elif window.end <= max(item.baseline, now):
      epoch = window.end and dt.datetime.fromtimestamp(window.end, dt.UTC).year == 1980
      reason = "invalid_epoch" if epoch else "empty_or_not_extended"
      prompt_retry = True
    elif window.start > item.utc + CLOCK_TOLERANCE:
      reason = "window_after_ack"
    elif not ready() or pending_receipt() != item:
      return "skipped"
    elif item.replay:
      # Replays can only reconfirm the original absolute range.
      previous = read_confirmed(now)
      reason = "confirmed" if previous == Confirmed(item.modified, item.data, window) else "replay_mismatch"
    elif not 0 <= now - item.modified < MAX_AGE:
      reason = "stale_download"
    else:
      record = Confirmed(item.modified, item.data, window)
      reason = "confirmed" if confirm_cache(record, now, log) else "cache_not_saved"
  except (OSError, ValueError) as exc:
    # Never issue another command on this connection with an ambiguous reply.
    reason = diagnostic(exc)
    prompt_retry = isinstance(exc, ModemRejected)
    age_ms = round(time.monotonic() * 1000) - item.sent_ms
  if not ready() or pending_receipt() != item:
    return "skipped"
  if reason == "confirmed":
    # Reuse the checked tmpfs receipt, not a persistent flag. Only a prompt
    # first readback on the very same tty may suppress one duplicate time write.
    path = SENT.with_suffix(".pending")
    if (item.port_ino and item.step == 0 and item.port_ino == port_inode(port)
        and 0 <= time.monotonic() - item.sent_ms / 1000 <= 5):
      try:
        path.replace(SENT.with_suffix(".recent"))
      except OSError:
        path.unlink(missing_ok=True)
    else:
      path.unlink(missing_ok=True)
    log.info(f"EG25 XTRA: deferred confirmed step={item.step+1} remaining_s={int(window.remaining(now))} age_ms={age_ms}")
    return "loaded"
  if item.step + 1 == len(READBACK_DELAYS):
    SENT.with_suffix(".pending").unlink(missing_ok=True)
    log.warning(f"EG25 XTRA: deferred exhausted reason={reason}; keeping previous cache")
    return "exhausted"
  log.info(f"EG25 XTRA: deferred retry step={item.step+1} reason={reason} age_ms={age_ms}")
  item._replace(step=item.step + 1).schedule(log, backoff=not prompt_retry)
  return "pending"


class AssistancePort(Serial):
  """Use the stock nonblocking AT port with bounded optional-assistance I/O."""
  def __init__(self, probe):
    self.read_limit = .05 if probe else .15
    self.write_limit = .1 if probe else 1.
    super().__init__(PORT, baudrate=115200, timeout=self.read_limit)

  def readline(self):
    # A stuck stream without a newline must not delay the native start.
    deadline = time.monotonic() + self.read_limit
    line = bytearray()
    while time.monotonic() < deadline and len(line) < 256:
      byte = self.read(1)
      if not byte:
        break
      line.extend(byte)
      if byte == b"\n":
        return bytes(line)
    if line:
      raise TimeoutError("incomplete modem reply")
    return b""

  def write(self, data):
    # Serial.write waits indefinitely on EAGAIN. Keep a single deadline
    # across partial writes, without changing the shared serial driver.
    deadline = time.monotonic() + self.write_limit
    pending = memoryview(data)
    while pending:
      left = deadline - time.monotonic()
      if left <= 0 or not select.select([], [self.fd], [], left)[1]:
        raise TimeoutError("modem write timeout")
      try:
        sent = os.write(self.fd, pending)
      except BlockingIOError:
        continue
      if not sent:
        raise OSError("short modem write")
      pending = pending[sent:]
    return len(data)


def _with_modem(ready, action, *, probe=False):
  with os.fdopen(os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o666), "r+") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not ready():
      return "skipped"
    with AssistancePort(probe) as port:
      port.reset_input_buffer()
      return action(port)


def load_modem(cached, ready, **options):
  return _with_modem(ready, lambda port: prepare(port, cached, ready, **options))


def probe_window(log):
  # Short read-only status check when the normal loader cannot run.
  # Never send a guessed date, upload a file, restart GNSS or wait for the network.
  deadline = time.monotonic() + .55

  def ready():
    return not DISABLE.exists() and time.monotonic() < deadline

  def sample():
    clock = startup_clock()
    return clock() if clock is not None else None

  try:
    samples = []
    status = _with_modem(ready, lambda port: read_window(port, sample, ready, log, "prestart", timeout=.25, samples=samples), probe=True)
    if status == "skipped" or not ready():
      return False
    # Only a prefilter. Never combine these samples with a later AT session.
    return "empty_pair" if samples == [EMPTY, EMPTY] else "probed"
  except TimeoutError:
    raise  # Preserve the operation and duration in the same session's summary.
  except Exception as exc:
    log.warning(f"EG25 XTRA: prestart status unavailable ({diagnostic(exc)})")
    return False


def parse_qlts(lines):
  """EG25 AT manual §6.8: modes 0/1 return GMT, even with a +32 suffix.

  The example puts DST inside the quotes; the response grammar puts it
  outside. Reject missing, ambiguous and out-of-range responses.
  """
  values = [s for s in lines if s.startswith("+QLTS:")]
  if len(values) != 1:
    return None
  match = re.fullmatch(r'\+QLTS:\s*"(\d{4}/\d\d/\d\d,\d\d:\d\d:\d\d)([+-]\d\d)(?:,([012])"|",([012]))', values[0])
  if not match or abs(int(match[2])) > 48:
    return None
  try:
    utc = dt.datetime.strptime(match[1], "%Y/%m/%d,%H:%M:%S").replace(tzinfo=dt.UTC).timestamp()
    if time_floor.in_range(utc):
      return utc, match[2], match[3] or match[4]
  except (ValueError, OverflowError, OSError):
    pass
  return None


class Startup:
  """One source and one write budget per native GNSS start. No network I/O."""
  def __init__(self, log, allow_wall_time):
    self.log = log
    self.allow_wall_time = allow_wall_time
    self.injection = TimeInjection(log, "prestart")
    self.upgrade = False
    self.empty_probe = False
    self.no_carrier = False
    self.wait_ms = 0

  def verified_handoff(self, limit):
    # No usable time after the probe and reset fallback. Only allow a short
    # handoff if timed already received the first of its two HTTPS replies.
    # No modem lock, serial commands, unverified UTC or extra startup budget.
    if self.select(verified_only=True):
      return True
    checking = CLOCK_REF.with_suffix(".checking")
    begin = time.monotonic()
    try:
      stamp = time_floor._read_record(checking)
      if not stamp or not 0 <= begin - float(stamp) < CLOCK_MAX_RTT:
        return False
      end = min(limit, begin + HANDOFF_WAIT, float(stamp) + CLOCK_MAX_RTT)
      for _ in range(5):
        left = end - time.monotonic()
        if left <= 0 or DISABLE.exists() or not checking.exists():
          break
        time.sleep(min(.05, left))
        if time.monotonic() < limit and self.select(verified_only=True):
          return True
      return time.monotonic() < limit and self.select(verified_only=True)
    except (OSError, ValueError):
      return False
    finally:
      self.wait_ms = round((time.monotonic() - begin) * 1000)

  def reset_hint(self, limit):
    """A recent carrier sample can assist the receiver, never set the OS clock."""
    now = time.monotonic()
    saved = time_floor.reset_floor(now, wall_time())
    if saved is None or time_floor.PROVISIONAL.with_suffix(".hint-used").exists():
      return False
    # Spend part of the existing startup budget on two read-only queries.
    # No network attach, no data connection, no CCLK guess and no polling.
    end = min(now + .65, limit)

    def ready():
      return (time.monotonic() < end and not DISABLE.exists() and not NTP_SYNC.exists()
              and startup_clock() is None and time_floor.pending())

    def sample(port):
      if not ready() or end-time.monotonic() < .3:
        return None
      try:
        lines = command(port, "AT+QLTS=0", timeout=.3, stage="qlts_0")
      except ModemRejected:
        self.no_carrier = True
        raise
      values = [s for s in lines if s != "AT+QLTS=0"]
      self.no_carrier = not values or (len(values) == 1 and re.fullmatch(r'\+QLTS:\s*""', values[0]) is not None)
      synced = parse_qlts(lines)
      if synced is None:
        self.injection.reason = "reset_no_cell_time"
        return None
      if not ready() or end-time.monotonic() < .3:
        return None
      current = parse_qlts(command(port, "AT+QLTS=1", timeout=.3, stage="qlts_1"))
      if current is None:
        self.injection.reason = "reset_no_cell_time"
        return None
      boot = time.monotonic()
      # Mode 0 is the last synchronization, NOT the current time. Only
      # accept a synchronization strictly inside this boot and after saved.
      if (synced[1:] != current[1:] or synced[0] <= saved or not 1 <= current[0]-synced[0] <= min(120, boot-2)
          or not boot-2 <= current[0]-saved <= time_floor.HINT_MAX_GAP):
        self.injection.reason = "reset_cell_inconsistent"
        return None
      return current[0] - boot

    self.injection.reason = "reset_cell_unavailable"
    try:
      offset = _with_modem(ready, sample, probe=True)
    except ModemRejected:
      self.injection.reason = "reset_cell_rejected"
      return False
    if not isinstance(offset, float) or not ready():
      return False
    self.source = "cell_hint"
    self.reset_utc = saved
    self.offset = offset
    self.injection.phase = "prestart cell_hint"
    self.log.info(f"EG25 XTRA: prestart source=cell_hint boot={time.monotonic():.1f}s")
    return True

  def can_hint(self, limit):
    # Last resort only: no active CAN probing and no additional wait.
    now = time.monotonic()
    if not self.no_carrier or not self.empty_probe or limit-now < MIN_LOAD_WINDOW:
      return False
    saved = time_floor.reset_floor(now, wall_time())
    if saved is None or DISABLE.exists() or NTP_SYNC.exists() or time_floor.PROVISIONAL.with_suffix(".hint-used").exists():
      return False
    from openpilot.system.qcomgpsd.pq_clock import hint_offset
    offset = hint_offset(now, saved)
    if offset is None:
      self.log.info("EG25 PQ: no qualified live clock at prestart")
      return False
    self.source = "can_hint"
    self.reset_utc = saved
    self.offset = offset
    self.injection.phase = "prestart can_hint"
    self.log.info(f"EG25 XTRA: prestart source=can_hint boot={now:.1f}s")
    return True

  def select(self, *, verified_only=False):
    # NTP or the short-lived reference published by timed after GPS/HTTPS
    # verification. Freeze the chosen offset, then recheck it before writes.
    verified = startup_clock()
    now = time.monotonic()
    if verified is not None:
      self.source = "verified"
      self.offset = verified() - now
    elif verified_only or NTP_SYNC.exists():
      return False
    elif self.allow_wall_time():
      # Preserve the native time-only path. System plausibility alone never
      # authorizes a download or file injection.
      self.source = "wall"
      self.offset = wall_time() - now
    else:
      hint = time_floor.receiver_hint(now, wall_time())
      if hint is None or time_floor.PROVISIONAL.with_suffix(".hint-used").exists():
        return False
      self.source = "rtc_hint"
      self.offset = hint - now
    self.upgrade = False
    self.injection.phase = "prestart rtc_hint" if self.source == "rtc_hint" else "prestart"
    self.log.info(f"EG25 XTRA: prestart source={self.source} boot={now:.1f}s")
    return True

  def clock(self):
    return self.offset + time.monotonic()

  def ready(self):
    if DISABLE.exists() or time.monotonic() >= self.injection.deadline or self.upgrade:
      return False
    verified = startup_clock()
    if self.source == "verified":
      return verified is not None and abs(verified() - self.clock()) <= CLOCK_TOLERANCE
    if verified is not None or NTP_SYNC.exists():
      self.upgrade = verified is not None and not self.injection.write_started
      return False
    if self.source == "wall":
      return self.allow_wall_time() and abs(wall_time() - self.clock()) <= CLOCK_TOLERANCE
    if self.source == "can_hint":
      from openpilot.system.qcomgpsd.pq_clock import hint_offset
      now = time.monotonic()
      sample = hint_offset(now, self.reset_utc)
      return (sample is not None and abs(sample-self.offset) < .25
              and time_floor.reset_floor(now, wall_time()) == self.reset_utc
              and now+2 <= self.clock() - self.reset_utc <= 24*HOUR)
    if self.source == "cell_hint":
      return (time_floor.reset_floor(time.monotonic(), wall_time()) == self.reset_utc
              and 0 < self.clock() - self.reset_utc <= time_floor.HINT_MAX_GAP)
    sample = time_floor.receiver_hint(time.monotonic(), wall_time())
    return sample is not None and abs(sample - self.clock()) < .25

  def time_only(self, port, *, replay_candidate=False):
    estimated = self.source in ("rtc_hint", "cell_hint", "can_hint")
    if self.source not in ("cell_hint", "can_hint"):
      self.injection.reason = {"verified": "no_usable_cache", "wall": "wall_time_only", "rtc_hint": "rtc_defer_offroad"}[self.source]
    blocked = modem_gate(port, self.ready)
    if blocked:
      self.injection.decision("skipped", blocked)
      return blocked
    if self.source == "verified":
      status = read_window(port, self.clock, self.ready, self.log, "prestart", timeout=.25)
      if status is None:
        return "skipped"
      if status.remaining(self.clock()):
        self.injection.window_age(status, self.clock())
        self.injection.decision("current", "receiver_valid")
    sent = self.injection.send(port, self.clock, self.ready, 1000 if self.source == "wall" else 5000, rtc_hint=estimated)
    if sent and estimated and not replay_candidate:
      self.injection.decision("time_only", self.injection.reason)
    return "time only" if sent else "skipped"

  def hint_replay(self, port, record, tier, limit):
    # Keep the original hint deadline, once-per-boot marker and force=0.
    # No new source of UTC, and no RAM transfer after a missing time ACK.
    # Recheck after acquiring the lock; parked maintenance may have
    # replaced a proof or sent a file since the read-only probe.
    if self.source == "can_hint" and (SENT.exists() or pending_receipt() is not None or
                                      read_confirmed(self.clock(), RTC_MARGIN) != record):
      self.injection.decision("skipped", "can_guard_changed")
      return "skipped"
    result = self.time_only(port, replay_candidate=True)
    if result != "time only":
      return result
    prefix = self.source.removesuffix("_hint")
    if not self.ready():
      self.injection.decision("time_only", f"{prefix}_guard_changed")
      return result
    if SENT.exists() or pending_receipt() is not None:
      self.injection.decision("time_only", f"{prefix}_already_sent")
      return result
    self.injection.deadline = limit  # Original absolute preload deadline, not a new timeout.

    def usable():
      if not record.usable(self.clock(), RTC_MARGIN):
        return False
      if self.source in ("cell_hint", "can_hint"):
        return self.ready() and self.clock() - self.reset_utc <= 24 * HOUR
      return time_floor.replay_tier(time.monotonic(), wall_time()) == tier

    # A time hint may reveal a valid window. Require two *new* zero-minute
    # replies after its ACK, on this locked connection. No epoch recovery here.
    for _ in range(2):
      if not self.ready() or not usable():
        self.injection.decision("time_only", f"{prefix}_guard_changed")
        return result
      lines = command(port, "AT+QGPSXTRADATA?", timeout=.2, stage=f"{prefix}_window")
      windows = [line for line in lines if line.startswith("+QGPSXTRADATA:")]
      empty = re.fullmatch(r'\+QGPSXTRADATA:\s*0,\s*"(\d{4}/\d\d/\d\d,\d\d:\d\d:\d\d)"', windows[0]) if len(windows) == 1 else None
      if empty:
        try:
          dt.datetime.strptime(empty[1], "%Y/%m/%d,%H:%M:%S")
        except ValueError:
          empty = None
      if not empty:
        self.injection.decision("time_only", f"{prefix}_not_empty_pair")
        return result
    if not receiver_stopped(port, self.ready) or not usable():
      self.injection.decision("time_only", f"{prefix}_guard_changed")
      return result
    self.injection.decision("replay", f"{prefix}_empty_{tier}h")
    return _transfer(port, record, EMPTY, self.ready, self.clock, usable, self.injection, starting=True, hint=prefix)

  def run(self, limit):
    self.injection.xtra, self.injection.reason = "skipped", "not_checked"
    # Never open the raw download or promote a new file on provisional time.
    cached = best_cache(self.clock(), starting=True) if self.source == "verified" else None
    budget = START_BUDGET if cached else (.65 if self.source in ("rtc_hint", "cell_hint", "can_hint") else 1.)
    self.injection.deadline = min(limit, time.monotonic() + budget)
    if cached is None:
      if self.source == "verified":
        self.log.info(f"EG25 XTRA: {self.injection.phase} no usable cache; time only")
      elif self.source in ("rtc_hint", "cell_hint", "can_hint"):
        tier = None
        if self.source == "can_hint":
          tier = 24 if self.empty_probe else None
          self.injection.reason = "can_no_valid_proof"
          if SENT.exists() or pending_receipt() is not None:
            self.injection.reason = "can_already_sent"
            return "skipped"
        elif self.source == "cell_hint":
          self.injection.reason = "cell_no_empty_pair"
          if self.empty_probe:
            tier = 24 if self.clock() - self.reset_utc <= 24 * HOUR else None
            self.injection.reason = "cell_no_valid_proof" if tier else "cell_over_24h"
        elif self.empty_probe:
          tier = time_floor.replay_tier(time.monotonic(), wall_time())
        record = read_confirmed(self.clock(), RTC_MARGIN) if tier else None
        if record:
          return _with_modem(self.ready, lambda port: self.hint_replay(port, record, tier, limit))
        if self.source == "can_hint":
          return "skipped"
      return _with_modem(self.ready, self.time_only, probe=True)
    return load_modem(cached, self.ready, clock=self.clock, log=self.log, phase=self.injection.phase,
                      injection=self.injection, rtc_hint=self.source == "rtc_hint", starting=True)


def before_start(start):
  if DISABLE.exists():
    return "disabled"
  # The read-only probe can overlap background time verification. Never
  # follow a timeout or ambiguous delivery with a second serial transaction.
  if startup_clock() is None:
    probe = probe_window(start.log)
    if not probe:
      return "unavailable"
    start.empty_probe = probe == "empty_pair"
  limit = time.monotonic() + START_BUDGET
  if not start.select() and not start.reset_hint(limit) and not start.verified_handoff(limit) and not start.can_hint(limit):
    start.injection.record("no_time")
    return "skipped"
  result = start.run(limit)
  txn = start.injection
  if result == "skipped" and start.upgrade and not txn.write_started and time.monotonic() < txn.deadline:
    previous = start.source
    if start.select(verified_only=True):
      start.log.info(f"EG25 XTRA: prestart handoff={previous}->verified")
      # At most one handoff; reacquire the shared lock and recheck all
      # modem state. No waiting, no extra time budget and no second upload.
      result = start.run(txn.deadline)
  return result


# One-way diagnostic handoff to the observer in this qcomgpsd process.
# Never use a history row to authorize an AT command or a position.
_startup_summary = None


def note_native_reply(cmd, terminal):
  # Only the two existing startup commands. Never store responses or positions.
  item = _startup_summary
  if item is not None and item[0] == os.getpid():
    key = "outport_ack" if cmd == 'AT+QGPSCFG="outport","usbnmea"' else "start_ack"
    cme = re.fullmatch(r"\+CME ERROR:\s*([0-9]{1,6})", terminal)
    item[3][key] = f"CME_{cme[1]}" if cme else "OK" if terminal == "OK" else "ERROR"


def take_startup_summary():
  global _startup_summary
  item, _startup_summary = _startup_summary, None
  if item and item[0] == os.getpid() and 0 <= time.monotonic() - item[1] <= 30:
    return item[2] + (item[3],) if item[3] else item[2]
  return None


def assist_start(log, allow_wall_time):
  global _startup_summary
  _startup_summary = None
  begin = time.monotonic()
  start = Startup(log, allow_wall_time)
  txn = start.injection
  details = {}
  result = None
  try:
    result = before_start(start)
  except BlockingIOError:
    if not txn.attempts:
      txn.record("busy")
    txn.reason = "busy"
  except (ValueError, OSError) as exc:
    log.warning(f"EG25 XTRA: {txn.phase} skipped ({diagnostic(exc)})")
    if isinstance(exc, TimeoutError):
      details.update(timeout_at=getattr(exc, "at_stage", "unknown"), timeout_ms=str(getattr(exc, "at_ms", "?")))
    if not txn.attempts:
      txn.record(f"unavailable error={type(exc).__name__}")
    if txn.xtra == "pending":
      txn.reason = "readback_unconfirmed"
    elif txn.xtra not in ("failed", "loaded", "reloaded", "rtc_reloaded", "cell_reloaded", "can_reloaded", "current"):
      txn.xtra, txn.reason = "failed", type(exc).__name__
  finally:
    # A busy, no-time, RTC-only or aborted start must not pass the parked
    # acknowledgement on to a later GNSS session. Never read it on estimated UTC.
    try:
      SENT.with_suffix(".recent").unlink(missing_ok=True)
    except OSError:
      pass
  if txn.xtra in ("replay", "upload"):
    txn.xtra, txn.reason = "skipped", "guard_changed"
  if txn.reason == "not_checked":
    txn.reason = "no_time" if txn.ack == "no_time" else (result or "unavailable").replace(" ", "_")
  source = getattr(start, "source", "none")
  summary = (source, txn.ack, txn.xtra, txn.reason)
  _startup_summary = (os.getpid(), time.monotonic(), summary + ((txn.age_h,) if txn.age_h else ()), details)
  elapsed = round((time.monotonic() - begin) * 1000)
  log.info(f"EG25 XTRA: prestart summary source={source} time_ack={txn.ack} xtra={txn.xtra} " +
           f"reason={txn.reason} xtra_age_h={txn.age_h or '?'} prestart_ms={elapsed} wait_ms={start.wait_ms} " +
           f"time_ack_ms={txn.time_ack_ms} upload_ms={txn.upload_ms} load_ack_ms={txn.load_ack_ms} readback_ms={txn.readback_ms}")
  if result is not None:
    log.info(f"EG25 XTRA: {txn.phase} {result}")


class Assistance:
  """Network and serial work stay off the clock publishing thread."""
  def __init__(self):
    self.verified_offset = None
    self.floor_checked = False
    self.rtc_probe = None
    self.rtc_checked = False
    self.rtc_rollback = False
    self.repair_until = 0.
    self.next_save = 0.
    self.last_parked = None
    self.next_fetch = self.next_check = 0.
    self.waiting_wifi = False
    self.was_offroad = False
    self.was_pending = False
    self.next_sync = 0.
    self.next_reference = 0.
    self.last_clock = None
    self.next_recovery = 0.
    self.retried_shutdown = False
    self.server = 0
    self.lock_misses = 0
    self.wake_at = 0.

  def lock_busy(self, log):
    delay = LOCK_DELAYS[min(self.lock_misses, len(LOCK_DELAYS) - 1)]
    self.lock_misses += 1
    self.wake_at = time.monotonic() + delay
    log.info(f"EG25 XTRA: modem busy; retry_s={delay}")

  def service_receipt(self, item, offroad, log):
    def ready():
      age = time.monotonic() - item.sent_ms / 1000
      return (0 <= age < RECEIPT_TTL and offroad() and self.clock_ok()
              and abs(wall_time() - item.utc - age) <= CLOCK_TOLERANCE)

    self.wake_at = max(self.wake_at, item.due_ms / 1000)
    if time.monotonic() < self.wake_at or not ready():
      return
    try:
      result = _with_modem(ready, lambda port: verify_receipt(port, item, ready, log), probe=True)
    except BlockingIOError:
      self.lock_busy(log)
      return
    self.lock_misses = 0
    self.wake_at = 0.
    if result == "pending":
      following = pending_receipt()
      self.wake_at = following.due_ms / 1000 if following else 0.
    elif result in ("loaded", "exhausted"):
      self.next_check = time.monotonic() + (HOUR if result == "loaded" else 300)
      if result == "loaded" and item.replay and ready():
        # A paired 1980 status could only replay the proven file. Reconsider
        # a fresher download on the next parked tick, never in this readback.
        now = wall_time()
        fresh = read_cache(CACHE, now)
        if fresh and daily_refresh(None, *fresh, now):
          self.next_check = 0.
    else:
      self.wake_at = time.monotonic() + 10
      log.info(f"EG25 XTRA: deferred paused status={result}")

  def confirm_time(self, utc):
    if abs(wall_time() - utc) <= CLOCK_TOLERANCE:
      self.verified_offset = utc - time.monotonic()

  def clock_ok(self):
    # A date later than the OS build alone isn't proof of synchronization.
    if self.verified_offset is not None:
      return abs(wall_time() - time.monotonic() - self.verified_offset) <= CLOCK_TOLERANCE
    if NTP_SYNC.exists():
      self.confirm_time(wall_time())
      return True
    return False

  @staticmethod
  def provisional():
    return time_floor.pending()

  def boot_estimate(self, saved, log):
    anchor = time_floor.rtc_anchor(saved)
    if anchor is None:
      log.info("EG25 clock: RTC no matching anchor; using floor")
      return saved
    counter = time_floor.read_rtc()
    now = time.monotonic()
    if counter is None or counter <= anchor:
      reason = "missing" if counter is None else "unchanged" if counter == anchor else "rollback"
      self.rtc_rollback |= reason == "rollback"
      log.warning(f"EG25 clock: RTC {reason}; using floor")
      return saved
    gap = counter - anchor
    if gap > time_floor.MAX_RTC_GAP or gap + 2 < now or not time_floor.in_range(saved + gap):
      log.warning(f"EG25 clock: RTC rejected gap={gap}s; using floor")
      return saved
    if self.rtc_probe is None:
      # Check that RTC is ticking on the next worker iteration. No sleep or
      # modem access here; NTP and the regular network check can still win.
      self.rtc_probe = (now, counter, anchor, saved)
      return None
    prev, last, old_anchor, old_saved = self.rtc_probe
    if (old_anchor != anchor or old_saved != saved or counter <= last
        or abs((counter - last) - (now - prev)) > 1.5):
      log.warning("EG25 clock: RTC inconsistent ticks; using floor")
      return saved
    log.info(f"EG25 clock: RTC estimate gap={gap}s offset={saved-anchor}s")
    return saved + gap

  def restore_floor(self, set_utc, log):
    if self.floor_checked or set_utc is None:
      return
    if time.monotonic() >= 180 or system_time_valid() or NTP_SYNC.exists() or time_floor.pending():
      self.floor_checked = True
      return
    if not parked_for_clock():
      return
    self.floor_checked = True
    try:
      saved = time_floor.load()
      if saved is None or saved - wall_time() < 86400:
        return
      target = self.boot_estimate(saved, log)
      if target is None:
        self.floor_checked = False
        return
      # Mark it before setting the clock so neither timed nor qcomgpsd can
      # mistake the plausible-looking date for this boot's verified time.
      time_floor.PROVISIONAL.touch(mode=0o600, exist_ok=False)
      if (DISABLE.exists() or system_time_valid() or NTP_SYNC.exists() or self.verified_offset is not None
          or saved - wall_time() < 86400 or not parked_for_clock()):
        time_floor.PROVISIONAL.unlink(missing_ok=True)
        return
      value = dt.datetime.fromtimestamp(target, dt.UTC).replace(tzinfo=None)
      set_utc(value)
      if abs(wall_time() - target) <= CLOCK_TOLERANCE:
        # A TLS check during the first RTC sample may have seen the old OS date.
        self.next_sync = 0.
        source = "rtc" if target != saved else "floor"
        log.info(f"EG25 clock: floor restored {value.date()} boot={time.monotonic():.1f}s provisional source={source}")
        if source == "rtc" and parked_for_clock() and not NTP_SYNC.exists():
          eligible = time_floor.record_hint(saved, target, time.monotonic())
          tier = time_floor.hint_tier(target - saved)
          log.info(f"EG25 clock: receiver hint eligible={eligible} tier_h={tier.hours if tier else 'off'} gap_s={target-saved}")
      else:
        log.warning("EG25 clock: floor not confirmed; waiting for synchronization")
    except (OSError, ValueError, OverflowError) as e:
      log.warning(f"EG25 clock: floor restore skipped ({type(e).__name__})")

  def checkpoint(self, now, log):
    # Only called after verification. No writes in the GPS message handler.
    parked = parked_for_clock()
    just_parked = parked and self.last_parked is False
    self.last_parked = parked
    try:
      if time_floor.pending():
        time_floor.PROVISIONAL.unlink(missing_ok=True)
        log.info("EG25 clock: provisional date superseded by verified time")
      if now < self.next_save and not just_parked:
        return
      self.next_save = now + 60  # retry a failed checkpoint, not on every worker tick
      rtc = time_floor.read_rtc()
      utc = wall_time()
      if self.verified_offset is not None and abs(utc - time.monotonic() - self.verified_offset) <= CLOCK_TOLERANCE:
        if rtc is not None and not self.rtc_checked:
          try:
            saved = time_floor.load()
          except OSError:
            saved = None  # An unreadable prior sample must not block a new checkpoint.
          anchor = time_floor.rtc_anchor(saved) if saved is not None else None
          if anchor is not None:
            error = saved + (rtc - anchor) - int(utc)
            log.info(f"EG25 clock: RTC compared error_s={error:+d} elapsed_s={rtc-anchor} boot={now:.1f}s")
            self.rtc_rollback |= rtc < anchor
          if self.rtc_rollback:
            # Rebuild lost history from actual verified checkpoints after
            # a counter rollback, even on a short drive. Never from QLTS.
            self.repair_until = now + 210
          self.rtc_checked = True
        checked, streak = time_floor.save(utc, rtc)
        if streak >= 2:
          self.repair_until = 0.
        self.next_save = now + (70 if now + 70 <= self.repair_until else 900)
        log.info(f"EG25 clock: floor saved boot={now:.1f}s rtc={'paired' if rtc is not None else 'unavailable'} " +
                 f"checked={checked} streak={streak}")
    except (OSError, ValueError) as e:
      log.warning(f"EG25 clock: floor save skipped ({type(e).__name__})")

  def tick(self, offroad, wifi, log, *, cache_clock=None):
    now = time.monotonic()
    parked = cache_clock is None and offroad()
    pending = PENDING.exists()
    if parked and (not self.was_offroad or (pending and not self.was_pending)):
      self.next_check = 0.
      self.retried_shutdown = False
    self.was_pending = pending
    self.was_offroad = parked
    # Handle an accepted transfer before any scheduled refresh, even after
    # timed restarted or the download changed. Never run this onroad.
    if parked:
      item = pending_receipt()
      if item is not None:
        self.service_receipt(item, offroad, log)
        return
    else:
      self.wake_at = 0.
      self.lock_misses = 0
    # A short-lived hotspot may appear between cache checks. Only wake a
    # deferred offline fetch; reconnecting cannot cancel a mirror backoff.
    connected = self.waiting_wifi and wifi()
    if not connected and now < self.next_fetch and (not parked or now < self.next_check):
      return
    utc = (cache_clock or wall_time)()
    cached = best_cache(utc)
    if not cached and not pending:
      self.next_check = now + 30
    if connected or now >= self.next_fetch:
      self.waiting_wifi = False
      self.next_fetch = now + 30
      fresh_for = REFRESH - (utc - cached[0]) if cached else 0
      if isinstance(cached, Confirmed):
        # A recent file timestamp need not mean a long receiver window.
        fresh_for = min(fresh_for, cached.window.remaining(utc) - 6 * HOUR)
      if fresh_for > 0 and (cache_clock is not None or self.clock_ok()):
        self.next_fetch = now + min(600, fresh_for)
      elif connected or wifi():
        # Retry other official mirrors on later ticks; never downgrade to HTTP.
        url = URLS[self.server % len(URLS)]
        self.server += 1
        self.next_fetch = now + 300
        try:
          if cache_clock is None:
            modified, data = download(url)
            received = wall_time()
          else:
            modified, data = download(url, clock=cache_clock)
            reference = startup_clock()
            if reference is None:
              raise XtraError("download: verified reference expired")
            received = reference()
          if DISABLE.exists() or not wifi() or abs((received - utc) - (time.monotonic() - now)) > CLOCK_TOLERANCE:
            raise XtraError("download: route, clock or enablement changed")
          if cache_clock is None:
            self.confirm_time(received)  # parse_download verified the TLS Date against UTC
          if not cached or (modified > cached[0] and data != cached[1]):
            save_cache(CACHE, modified, data)
            cached = best_cache(received)
            self.next_check = 0.
            log.info("EG25 XTRA: cache updated")
          else:
            # Identical content cannot extend a file's validity. Avoid polling
            # the mirror every five minutes solely because the window is short.
            self.next_fetch = now + HOUR
        except Exception as e:
          log.warning(f"EG25 XTRA: download skipped ({diagnostic(e)})")
      else:
        self.waiting_wifi = True

    if cache_clock is not None or (pending and now < self.next_recovery):
      return
    recover = pending
    if (cached or recover) and now >= self.next_check and self.clock_ok() and offroad():
      self.next_check = now + 60
      if recover:
        self.next_recovery = now + 300
        try:
          result = load_modem(cached, lambda: offroad() and self.clock_ok() and PENDING.exists(),
                              recover=True, log=log, phase="recovery")
        except BlockingIOError:
          result = "busy"
        if result in ("loaded", "time refreshed", "pending"):
          PENDING.unlink(missing_ok=True)
        log.info(f"EG25 health: offroad service {result}")
      else:
        try:
          result = load_modem(cached, lambda: offroad() and self.clock_ok(), log=log, phase="offroad")
        except BlockingIOError:
          self.lock_busy(log)
          self.next_check = self.wake_at
          return
      self.lock_misses = 0
      self.wake_at = time.monotonic() + READBACK_DELAYS[0] if result == "pending" else 0.
      # IsOffroad can precede the native GNSS shutdown, even after a good
      # fix cleared PENDING. Release the lock and recheck once on a later
      # worker tick. Re-read UTC, parking state, cache and modem from scratch.
      if (result == "active" or (recover and result == "busy")) and not self.retried_shutdown:
        self.retried_shutdown = True
        delay = 2 if result == "active" else 10
        self.wake_at = self.next_check = time.monotonic() + delay
        if recover:
          self.next_recovery = self.next_check
        log.info(f"EG25 XTRA: awaiting native shutdown status={result} retry_s={delay}")
      if result in ("current", "loaded", "already sent", "disabled", "unsupported"):
        self.next_check = now + HOUR
      log.info(f"EG25 XTRA: {result}")

  def sync(self, wifi, set_utc, log):
    self.restore_floor(set_utc, log)
    now = time.monotonic()
    plausible = system_time_valid()
    trusted = plausible and self.clock_ok()
    if trusted:
      self.checkpoint(now, log)
    valid = plausible and (trusted or not self.provisional())
    state = (valid, trusted)
    if state != self.last_clock:
      log.info(f"EG25 clock: boot={now:.1f}s valid={valid} verified={trusted}")
      self.last_clock = state
      if trusted:
        # A trust transition may re-enable parked maintenance, not another
        # network attempt immediately after this worker just tried one.
        self.next_check = 0.
        self.next_reference = 0.
      else:
        self.next_sync = 0.
    if trusted and now >= self.next_reference:
      self.next_reference = now + 60
      remember_clock(wall_time())
    if trusted or now < self.next_sync or not wifi():
      return
    wall_offset = wall_time() - now
    self.next_sync = now + (10 if now < 180 else 300)
    checking = CLOCK_REF.with_suffix(".checking")
    try:
      self._verify_wifi(set_utc, log, wall_offset, checking)
    except ClockCheckError as e:
      log.warning(f"EG25 clock: network check deferred {e}")
    finally:
      try:
        checking.unlink(missing_ok=True)
      except OSError:
        pass

  def _verify_wifi(self, set_utc, log, wall_offset, checking):
    utc = network_utc(log, checking)
    # NTP or GPS may have completed while curl was running. Never replace
    # their time with a previous request or consume a sample across a jump.
    if DISABLE.exists() or abs(wall_time() - time.monotonic() - wall_offset) > CLOCK_TOLERANCE:
      return
    if system_time_valid() and self.clock_ok():
      return
    if system_time_valid() and not self.provisional() and abs(wall_time() - utc) > CLOCK_TOLERANCE:
      log.warning("EG25 clock: network and valid system time disagree")
      return
    remember_clock(utc)
    # Never step an onroad system clock from this optional worker. In that
    # case use UTC only for receiver assistance, leaving AGNOS/timed in charge.
    if (set_utc is not None and (not system_time_valid() or self.provisional())
        and not NTP_SYNC.exists() and not DISABLE.exists() and parked_for_clock()):
      set_utc(dt.datetime.fromtimestamp(utc, dt.UTC).replace(tzinfo=None))
    self.confirm_time(utc)
    self.next_check = 0.
    log.info(f"EG25 clock: Wi-Fi time verified at boot={time.monotonic():.1f}s")

  def maintain(self, parked, wifi, set_utc, log):
    if DISABLE.exists():
      return
    try:
      self.sync(wifi, set_utc, log)
    except Exception as e:
      log.warning(f"EG25 clock: network check deferred ({type(e).__name__})")
    if system_time_valid() and not self.provisional():
      self.tick(parked, wifi, log)
    elif self.rtc_rollback and not DISABLE.exists():
      # A short hotspot can disappear before the OS corrects its date.
      # Only verified UTC may refresh the download; no serial work or
      # promotion of the provisional clock, even if the car parks mid-fetch.
      reference = startup_clock()
      if reference is not None:
        self.tick(parked, wifi, log, cache_clock=reference)

  def run(self, set_utc=None):
    from openpilot.common.swaglog import cloudlog
    from openpilot.common.hardware.comma.hardware import get_default_route_iface

    history = None
    if not DISABLE.exists():
      try:
        from threading import Thread
        from openpilot.common.params import Params
        from openpilot.system.qcomgpsd.pq_clock import HistoryJob, observe
        Thread(target=observe, args=(DISABLE, cloudlog), name="eg25-pq", daemon=True).start()
        params = Params()
        history = HistoryJob()
      except Exception as exc:
        cloudlog.warning(f"EG25 PQ: disabled ({type(exc).__name__})")

    def parked():
      return (parked_for_clock() and not DISABLE.exists()
              and Path(PORT).exists() and system_time_valid())

    def wifi():
      return get_default_route_iface() == "wlan0"

    while True:
      try:
        self.maintain(parked, wifi, set_utc, cloudlog)
      except Exception as e:
        cloudlog.warning(f"EG25 XTRA: maintenance deferred ({diagnostic(e)})")
      if history is not None:
        try:
          history.tick(parked() and not self.provisional() and self.clock_ok(), params)
          if history.done and history.child is None:
            history = None
        except Exception as exc:
          history = None
          cloudlog.warning(f"EG25 PQ: history unavailable ({type(exc).__name__})")
      # Only the background worker sleeps, never qcomgpsd or the clocks loop.
      now = time.monotonic()
      delay = 2 if now < 180 else 10
      if self.wake_at > now:
        delay = min(delay, self.wake_at - now)
      time.sleep(delay)
