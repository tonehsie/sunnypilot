import datetime as dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from opendbc.car.structs import CarParams
from openpilot.system.qcomgpsd import fix_history, pq_clock as pq, time_floor as floor

DAY = pq.DAY
BASE = int(dt.datetime(2026, 12, 29, 4, tzinfo=dt.UTC).timestamp())
# Synthetic epoch and counter, not a stored calibration for any particular car.
RAW = 2191 * DAY + 12 * 3600
A, B, C = ("B" + c * 12 for c in "abc")


def frame(raw, month=14):
  count, s = divmod(raw, DAY)
  h, s = divmod(s, 3600)
  m, s = divmod(s, 60)
  bits = (count >> 5) << 28 | month << 35 | (count & 31) << 39 | h << 44 | m << 49 | s << 55
  return bits.to_bytes(8, "little")


def fit(tag, delta=0, correction=8, jump=0):
  return pq.learn(RAW+delta+jump-correction, [(t, BASE+delta+t) for t in range(20, 25)], tag)


class TestPQ(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    for name in ("SAVED", "PROVISIONAL", "RTC"):
      self.enterContext(patch.object(floor, name, root / name))
    self.enterContext(patch.object(floor, "min_date", return_value=dt.datetime(2025, 1, 1)))
    self.disabled = root / "disabled"
    self.tag = self.enterContext(patch.object(fix_history, "boot_tag", return_value=C))

  def test_relative_day_carry_and_year_boundary(self):
    for count, date in ((2162, "2026-11-30"), (2163, "2026-12-01"), (2193, "2026-12-31"), (2194, "2027-01-01")):
      relative = pq.relative(*pq.fields(frame(count*DAY)))
      self.assertEqual(dt.date(1970, 1, 1) + dt.timedelta(days=18625+relative//DAY), dt.date.fromisoformat(date))
    stream = pq.Pairs()
    for t in range(5):
      for bus in (1, 0):
        result = stream.add(bus, t, frame(3168*DAY-2+t))
    self.assertEqual(result, (4, 3168*DAY-2))
    for data in (frame(RAW, 12), frame(0), frame(4095*DAY)):
      self.assertIsNone(pq.relative(*pq.fields(data)))

  def test_no_one_sided_stale_duplicate_or_mismatched_frames(self):
    for fault in ("missing", "wrong", "duplicate", "skew", "stale", "short"):
      stream = pq.Pairs()
      for i in range(5):
        self.assertIsNone(stream.add(0, i, frame(RAW+i)))
        if i == 3 and fault == "missing":
          continue
        data = frame(RAW+i)
        if i == 3:
          data = {"wrong": frame(RAW+i+1), "duplicate": frame(RAW+i-1),
                  "stale": data[:7] + b"\x80", "short": data[:7]}.get(fault, data)
        self.assertIsNone(stream.add(1, i + (.22 if i == 3 and fault == "skew" else 0), data), fault)

  def test_correction_learned_only_on_distinct_days_and_boot_ids(self):
    self.assertFalse(fit(A, correction=6.65).qualified())
    self.assertFalse(fit(A, DAY, 6.84).qualified())
    self.assertFalse(fit(B, 3600, 6.84).qualified())
    self.assertTrue(fit(B, DAY, 6.84).qualified())
    model = pq.load()
    self.assertEqual((model.epoch, model.adjust), (18625, 6840))
    self.assertEqual(model.estimate(RAW+DAY-6.84), BASE+DAY)
    self.assertEqual(pq.model_path().stat().st_mode & 0o777, 0o600)
    self.assertIn("已跨日核對", pq.status())

  def test_changed_clock_or_relative_day_requires_relearning(self):
    fit(A)
    self.assertTrue(fit(B, DAY).qualified())
    self.assertFalse(fit(C, DAY+3600, 4).qualified())
    self.assertFalse(fit(A, 2*DAY, 4, jump=-DAY).qualified())
    self.assertFalse(fit(B, 10*DAY, 4, jump=-DAY).qualified())
    self.assertIsNone(fit(C, 11*DAY, 61))
    self.assertIsNone(pq.load())

  def test_reject_unstable_fix_sequence_and_unknown_boot(self):
    self.assertIsNone(fit("?"))
    fixes = [(t, BASE+t) for t in range(5)]
    self.assertIsNone(pq.learn(RAW, fixes[:4], A))
    self.assertIsNone(pq.learn(RAW, [*fixes[:4], (4, BASE+6)], A))
    self.assertIsNone(pq.learn(RAW, [*fixes[:4], (7, BASE+4)], A))
    self.assertIsNone(pq.load())

  def test_live_record_bound_to_boot_age_floor_and_model(self):
    fit(A)
    model = fit(B, DAY)
    saved = model.last + 100
    utc = saved + 40000
    offset = RAW + (utc-BASE) - 8 - 18

    def live(tag=C, value=offset):
      floor._write_record(pq.live_path(), f"{tag}:17000:{value*1000}".encode())

    live()
    self.assertEqual(pq.hint_offset(18., saved), utc-18)
    self.assertIsNone(pq.hint_offset(19.01, saved))
    self.assertIsNone(pq.hint_offset(16., saved))
    self.assertIsNone(pq.hint_offset(18., utc-10))
    self.assertIsNone(pq.hint_offset(18., utc-DAY-1))
    live(tag=A)
    self.assertIsNone(pq.hint_offset(18., saved))
    live(tag=B)
    self.tag.return_value = B
    self.assertIsNone(pq.hint_offset(18., saved))
    self.tag.return_value = C
    live(value=offset+DAY)
    self.assertIsNone(pq.hint_offset(18., saved))
    live(value=offset+2*DAY)
    self.assertIsNone(pq.hint_offset(18., saved+2*DAY))
    live()
    pq.live_path().chmod(0o644)
    self.assertIsNone(pq.hint_offset(18., saved))
    live()
    pq.model_path().write_bytes(b"invalid")
    self.assertIsNone(pq.hint_offset(18., saved))

  def test_explicit_car_may_bridge_late_params_but_never_override_live_mismatch(self):
    params = {"CarPlatformBundle": {"platform": pq.SHARAN}}
    self.assertFalse(pq._sharan(params, "CarParams"))
    self.assertTrue(pq._sharan(params, "CarParams", allow_fixed=True))
    params["CarParams"] = CarParams.new_message(carFingerprint="OTHER").to_bytes()
    self.assertFalse(pq._sharan(params, "CarParams", allow_fixed=True))
    params["CarParams"] = CarParams.new_message(carFingerprint=pq.SHARAN).to_bytes()
    self.assertTrue(pq._sharan(params, "CarParams"))

  def sample(self, params, *, bad=False, expected=None):
    sock = Mock()
    now = self.enterContext(patch.object(pq.time, "monotonic", return_value=13.))
    self.enterContext(patch.object(pq.time, "time", return_value=BASE+DAY+200))
    self.enterContext(patch.object(floor, "reset_floor", return_value=BASE+DAY+190))

    def events():
      for t in range(13, 18):
        now.return_value = float(t)
        data = frame(RAW + DAY + 3600 - 8 + t)
        yield NS(valid=True, logMonoTime=t*10**9, can=[NS(src=bus, address=2000, dat=data) for bus in (2, 0, 1)])
      self.assertEqual(pq.hint_offset(18., BASE+DAY+190), expected)
      if bad:
        self.assertTrue(pq.live_path().exists())
        now.return_value = 18.
        yield NS(valid=True, logMonoTime=18*10**9, can=[NS(src=1, address=2000, dat=frame(RAW))])
        self.assertFalse(pq.live_path().exists())
      now.return_value = 59.
      yield None

    sock.recv_one.side_effect = events()
    self.assertIsNone(pq._capture(params, sock, C, self.disabled, Mock()))
    sock.sub_sock.assert_called_once_with("can", timeout=250)

  def test_observer_invalidates_live_record_immediately_on_discontinuity(self):
    fit(A)
    fit(B, DAY)
    self.sample({"CarPlatformBundle": {"platform": pq.SHARAN}}, bad=True, expected=BASE+DAY+3600)
    self.assertFalse(pq.live_path().exists())

  def test_observer_without_current_or_fixed_car_cannot_authorize(self):
    fit(A)
    fit(B, DAY)
    self.sample({})
    self.assertFalse(pq.live_path().exists())

  def test_observer_can_publish_before_current_car_params_on_selected_car(self):
    fit(A)
    fit(B, DAY)
    self.sample({"CarPlatformBundle": {"platform": pq.SHARAN}}, expected=BASE+DAY+3600)
    self.assertIsNone(pq.hint_offset(59., BASE+DAY+190))

  def test_trainer_requires_native_fixes_and_verified_date_checkpoint(self):
    params = {"CarParams": CarParams.new_message(carFingerprint=pq.SHARAN).to_bytes()}
    now = self.enterContext(patch.object(pq.time, "monotonic", return_value=19.))
    sock = Mock()

    def events():
      for i in range(25):
        t = 20+i
        now.return_value = float(t)
        if i == 5:
          floor.save(BASE+t)
          floor.PROVISIONAL.touch()
        if i == 10:
          floor.PROVISIONAL.unlink()
        if i == 20:
          self.assertIsNone(pq.load())
        gps = NS(source="other" if 10 <= i < 15 else "qcomdiag", hasFix=i != 19,
                 verticalAccuracy=5, unixTimestampMillis=(BASE+t)*1000)
        yield NS(gpsLocation=gps, logMonoTime=t*10**9, valid=True)

    sock.recv_one.side_effect = events()
    pq._train(params, sock, A, (17, RAW-8), self.disabled, Mock())
    self.assertEqual(pq.load(), pq.Model(18625, 8000, 0, BASE+44, A))

  def test_late_live_fix_recovers_after_unstable_first_sample(self):
    params = {"CarParams": CarParams.new_message(carFingerprint=pq.SHARAN).to_bytes()}
    now = self.enterContext(patch.object(pq.time, "monotonic", return_value=19.))
    floor.save(BASE+1100)
    sock = Mock()

    def events():
      for t in range(1101, 1107):
        now.return_value = t
        stamp = BASE+t+(2 if t == 1101 else 0)
        gps = NS(source="qcomdiag", hasFix=True, verticalAccuracy=3, unixTimestampMillis=stamp*1000)
        yield NS(gpsLocation=gps, logMonoTime=t*10**9, valid=True)

    sock.recv_one.side_effect = events()
    pq._train(params, sock, B, (17, RAW-8), self.disabled, Mock())
    self.assertEqual(pq.load(), pq.Model(18625, 8000, 0, BASE+1106, B))
    now.return_value = 1818
    pq._train(params, sock, C, (17, RAW-8), self.disabled, Mock())
    self.assertEqual(sock.recv_one.call_count, 6)
