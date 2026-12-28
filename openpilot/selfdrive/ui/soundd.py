import math
import os
import numpy as np
import stat
import threading
import time
import wave
from contextlib import suppress

from openpilot.cereal import log, messaging, custom
from openpilot.common.basedir import BASEDIR
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import Ratekeeper
from openpilot.common.utils import retry
from openpilot.common.swaglog import cloudlog

from openpilot.system import micd
from openpilot.common.hardware import HARDWARE

from openpilot.sunnypilot.selfdrive.ui.quiet_mode import QuietMode

SAMPLE_RATE = 48000
SAMPLE_BUFFER = 4096 # (approx 100ms)
MAX_VOLUME = 1.0
MIN_VOLUME = 0.1
ALERT_RAMP_TIME = 4 # seconds to ramp to max volume for immediate warnings
SELFDRIVE_STATE_TIMEOUT = 5 # 5 seconds
FILTER_DT = 1. / (micd.SAMPLE_RATE / micd.FFT_SAMPLES)

AMBIENT_DB = 26 # DB where MIN_VOLUME is applied
DB_SCALE = 30 # AMBIENT_DB + DB_SCALE is where MAX_VOLUME is applied

VOLUME_BASE = 20
if HARDWARE.get_device_type() == "tizi":
  AMBIENT_DB = 30
  VOLUME_BASE = 10

AudibleAlert = log.SelfdriveState.AudibleAlert
AudibleAlertSP = custom.SelfdriveStateSP.AudibleAlert

# The HUD refreshes this tmpfs marker only while it draws a red Warning sign.
_WARNING_STAMP = f"/dev/shm/sunnypilot-hud-warning-{os.getuid()}.stamp"
_WARNING_LEASE_NS = 600_000_000


def _hud_warning_deadline():
  try:
    st = os.stat(_WARNING_STAMP, follow_symlinks=False)
    if (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1 and st.st_size == 0 and
        st.st_mtime_ns > 0 and 0 <= time.monotonic_ns() - st.st_mtime_ns < _WARNING_LEASE_NS):
      return st.st_mtime_ns + _WARNING_LEASE_NS
  except OSError:
    pass
  return 0


sound_list_sp: dict[int, tuple[str, int | None, float]] = {
  # AudibleAlertSP, file name, play count (none for infinite)
  AudibleAlertSP.promptSingleLow: ("prompt_single_low.wav", 1, MAX_VOLUME),
  AudibleAlertSP.promptSingleHigh: ("prompt_single_high.wav", 1, MAX_VOLUME),
}

sound_list: dict[int, tuple[str, int | None, float]] = {
  # AudibleAlert, file name, play count (none for infinite)
  AudibleAlert.engage: ("engage.wav", 1, MAX_VOLUME),
  AudibleAlert.disengage: ("disengage.wav", 1, MAX_VOLUME),
  AudibleAlert.refuse: ("refuse.wav", 1, MAX_VOLUME),

  AudibleAlert.prompt: ("warning.wav", 1, MAX_VOLUME),
  AudibleAlert.promptRepeat: ("warning.wav", None, MAX_VOLUME),
  AudibleAlert.promptDistracted: ("dm_warning.wav", None, MAX_VOLUME),

  AudibleAlert.preAlert: ("pre_alert.wav", 1, MAX_VOLUME),

  AudibleAlert.warningSoft: ("critical.wav", None, MAX_VOLUME),
  AudibleAlert.warningImmediateSystem: ("critical.wav", None, MAX_VOLUME),
  AudibleAlert.warningImmediateUser: ("dm_critical.wav", None, MAX_VOLUME),

  **sound_list_sp,
}

# sunnypilot: immediate warnings ramp up in volume, without upstream's switch to a max sound
RAMP_ALERTS = (AudibleAlert.warningImmediateSystem, AudibleAlert.warningImmediateUser)


def check_selfdrive_timeout_alert(sm):
  ss_missing = time.monotonic() - sm.recv_time['selfdriveState']

  if ss_missing > SELFDRIVE_STATE_TIMEOUT:
    if (sm['selfdriveState'].enabled or sm['selfdriveStateSP'].mads.enabled) and (ss_missing - SELFDRIVE_STATE_TIMEOUT) < 10:
      return True

  return False


class Soundd(QuietMode):
  def __init__(self):
    super().__init__()

    self.load_sounds()

    self.current_alert = AudibleAlert.none
    self.current_volume = MIN_VOLUME
    self.current_sound_frame = 0

    self.ramp_start_volume = MIN_VOLUME
    self.ramp_start_time = 0.

    self.selfdrive_timeout_alert = False
    self.pending_stop = False
    self._tw_voice = None
    self._sign_until_ns = 0
    self._sign_frame = 0  # owned by the audio callback; never reuse the native alert cursor

    self.spl_filter_weighted = FirstOrderFilter(0, 2.5, FILTER_DT, initialized=False)

  def load_sounds(self):
    self.loaded_sounds: dict[int, np.ndarray] = {}

    # Load all sounds
    for sound in sound_list:
      filename, _, _ = sound_list[sound]

      with wave.open(BASEDIR + "/openpilot/selfdrive/assets/sounds/" + filename, 'r') as wavefile:
        assert wavefile.getnchannels() == 1
        assert wavefile.getsampwidth() == 2
        assert wavefile.getframerate() == SAMPLE_RATE

        length = wavefile.getnframes()
        self.loaded_sounds[sound] = np.frombuffer(wavefile.readframes(length), dtype=np.int16).astype(np.float32) / (2**16/2)

  def get_sound_data(self, frames): # get "frames" worth of data from the current alert sound, looping when required

    ret = np.zeros(frames, dtype=np.float32)

    voice_allowed = False
    speed_chime = False
    if self.should_play_sound(self.current_alert):
      self._sign_frame = 0
      num_loops = sound_list[self.current_alert][1]
      sound_data = self.loaded_sounds[self.current_alert]
      written_frames = 0

      current_sound_frame = self.current_sound_frame % len(sound_data)
      loops = self.current_sound_frame // len(sound_data)

      while written_frames < frames and (num_loops is None or loops < num_loops):
        available_frames = sound_data.shape[0] - current_sound_frame
        frames_to_write = min(available_frames, frames - written_frames)
        ret[written_frames:written_frames+frames_to_write] = sound_data[current_sound_frame:current_sound_frame+frames_to_write]
        written_frames += frames_to_write
        self.current_sound_frame += frames_to_write
        current_sound_frame = self.current_sound_frame % len(sound_data)
        loops = self.current_sound_frame // len(sound_data)
        if self.pending_stop and current_sound_frame == 0:
          self.current_alert = AudibleAlert.none
          self.pending_stop = False
          break
    elif self.current_alert == AudibleAlert.none and not self.enabled and time.monotonic_ns() < self._sign_until_ns:
      voice_allowed = True  # mix only with our optional speed-limit reminder, never native alerts
      speed_chime = True
      sample = self.loaded_sounds[AudibleAlertSP.promptSingleLow]
      written = 0
      while sample.size and written < frames:
        count = min(frames - written, sample.size - self._sign_frame)
        ret[written:written+count] = sample[self._sign_frame:self._sign_frame+count]
        self._sign_frame = (self._sign_frame + count) % sample.size
        written += count
    else:
      self._sign_frame = 0
      voice_allowed = self.current_alert == AudibleAlert.none and not self.enabled

    volume = self.current_volume
    voice = self._tw_voice
    if voice is not None:
      try:
        if voice_allowed:
          voice.render(ret, True, time.monotonic(), volume, speed_chime)
        else:
          # A native alert owns the entire buffer; never pass it to the optional mixer.
          voice.pause()
      except Exception:
        # Optional audio must never abort the PortAudio callback; no logging/I/O here.
        self._tw_voice = None

    return ret * volume

  def callback(self, data_out: np.ndarray, frames: int, time, status) -> None:
    if status:
      cloudlog.warning(f"soundd stream over/underflow: {status}")
    data_out[:frames, 0] = self.get_sound_data(frames)

  def update_alert(self, new_alert):
    current_alert_played_once = self.current_alert == AudibleAlert.none or self.current_sound_frame >= len(self.loaded_sounds[self.current_alert])
    # let looping sounds finish the current loop instead of cutting off mid tone
    if new_alert == AudibleAlert.none and self.current_alert != AudibleAlert.none and sound_list[self.current_alert][1] is None:
      if current_alert_played_once:
        self.pending_stop = True
      else:
        self.current_alert = AudibleAlert.none
        self.current_sound_frame = 0
      return
    self.pending_stop = False
    if self.current_alert != new_alert and (new_alert != AudibleAlert.none or current_alert_played_once):
      if new_alert in RAMP_ALERTS:
        self.ramp_start_volume = self.current_volume
        self.ramp_start_time = time.monotonic()
      self.current_alert = new_alert
      self.current_sound_frame = 0

  def get_audible_alert(self, sm):
    if sm.updated['selfdriveState']:
      new_alert = sm['selfdriveState'].alertSound.raw
      self.update_alert(new_alert)
    elif check_selfdrive_timeout_alert(sm):
      self.update_alert(AudibleAlert.warningImmediateSystem)
      self.selfdrive_timeout_alert = True
    elif self.selfdrive_timeout_alert:
      self.update_alert(AudibleAlert.none)
      self.selfdrive_timeout_alert = False

  def update_tw_chimes(self, sm, tw_sm):
    voice = self._tw_voice
    if voice is None:
      return
    # Only the audio callback pauses for native sounds. Track the current site
    # throughout the interruption; Quiet Mode or invalid car state still revokes it.
    permitted = sm.alive['selfdriveState'] and sm.valid['selfdriveState'] and not self.enabled
    try:
      tw_sm.update(0)
      voice.update(tw_sm, time.monotonic(), permitted)
    except Exception:
      self._tw_voice = None  # detach the mixer before attempting best-effort HUD cleanup
      with suppress(Exception):
        voice.revoke(time.monotonic())
      cloudlog.exception("Optional TW road chimes disabled for this drive")

  def calculate_volume(self, weighted_db):
    volume = ((weighted_db - AMBIENT_DB) / DB_SCALE) * (MAX_VOLUME - MIN_VOLUME) + MIN_VOLUME
    return math.pow(VOLUME_BASE, (np.clip(volume, MIN_VOLUME, MAX_VOLUME) - 1))

  @retry(attempts=10, delay=3)
  def get_stream(self, sd):
    # reload sounddevice to reinitialize portaudio
    sd._terminate()
    sd._initialize()
    return sd.OutputStream(channels=1, samplerate=SAMPLE_RATE, callback=self.callback, blocksize=SAMPLE_BUFFER)

  def soundd_thread(self):
    # sounddevice must be imported after forking processes
    import sounddevice as sd
    micd.patch_sounddevice(sd)

    sm = messaging.SubMaster(['selfdriveState', 'selfdriveStateSP', 'soundPressure'])

    with self.get_stream(sd) as stream:
      def load_tw_chimes():
        try:
          from openpilot.sunnypilot.tw_alerts.audio import Chimes
          self._tw_voice = Chimes()
        except Exception:
          cloudlog.exception("Optional TW road chimes unavailable")

      tw_sm = None
      if HARDWARE.get_device_type() == "tizi" and not os.path.exists("/data/disable_tw_road_voice"):
        try:
          from openpilot.sunnypilot.tw_alerts.audio import GPS_SERVICES
          tw_sm = messaging.SubMaster(list(GPS_SERVICES))
          threading.Thread(target=load_tw_chimes, daemon=True).start()
        except Exception:
          cloudlog.exception("Optional TW GPS unavailable")

      rk = Ratekeeper(20)

      cloudlog.info(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      while True:
        sm.update(0)

        self.load_param()

        # freeze volume during alerts to avoid mic feedback increasing volume
        if sm.updated['soundPressure']:
          self.spl_filter_weighted.update(sm["soundPressure"].soundPressureWeightedDb)
          if self.current_alert == AudibleAlert.none:
            self.current_volume = self.calculate_volume(float(self.spl_filter_weighted.x))

        self.get_audible_alert(sm)
        # No GPS/plan subscriptions or work in the audio callback to fetch UI state.
        self._sign_until_ns = (_hud_warning_deadline() if self.current_alert == AudibleAlert.none and not self.enabled and
                               sm.alive['selfdriveState'] and sm.valid['selfdriveState'] else 0)
        if tw_sm is not None:
          self.update_tw_chimes(sm, tw_sm)

        # Ramp up immediate warning sounds over 4s
        if self.current_alert in RAMP_ALERTS:
          elapsed = time.monotonic() - self.ramp_start_time
          ramp_vol = float(np.interp(elapsed, [0, ALERT_RAMP_TIME], [self.ramp_start_volume, MAX_VOLUME]))
          self.current_volume = max(self.current_volume, ramp_vol)

        rk.keep_time()

        assert stream.active


def main():
  s = Soundd()
  s.soundd_thread()


if __name__ == "__main__":
  main()
