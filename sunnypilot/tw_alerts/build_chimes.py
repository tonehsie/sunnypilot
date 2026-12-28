"""Rebuild five offline 48 kHz mono bell patterns; no speech or TTS."""
import wave
from pathlib import Path

import numpy as np

RATE = 48000
# Keep the original two bells byte-for-byte. New patterns use a trimmed,
# mono Sound chime (dominant frequency 1047 Hz); no synthesis on the device.
PATTERNS = {"sign": ((900, 640), .21), "fixed": ((730,), .25)}
# Target frequencies, seconds between onsets, duration of each strike.
SAMPLED = {"mobile": ((1390, 1390), .17, .115),
           "tech": ((800, 1060, 1420), .16, .125),
           "section": ((1240, 810), .44, .34)}


def chime(tones, step):
  duration = .32 if len(tones) > 1 else .48
  t = np.arange(round(RATE * duration)) / RATE
  env = (1 - np.exp(-t / .004)) * np.exp(-t / (duration * .25)) * np.clip((duration - t) / .035, 0, 1)
  start_step = round(RATE * step)
  out = np.zeros(len(t) + (len(tones) - 1) * start_step)
  for i, hz in enumerate(tones):
    phase = 2 * np.pi * hz * t
    out[i*start_step:i*start_step+len(t)] += env * (np.sin(phase) + .24*np.sin(2*phase) + .08*np.sin(3*phase))
  # Preserve the reference peak. The mixer applies the output trim after its limiter.
  return np.rint(out * (21900 / np.max(np.abs(out)))).astype("<i2")


def sampled_chime(tones, step, duration):
  with wave.open(str(Path(__file__).with_name("bell_source.wav")), "rb") as f:
    if (f.getnchannels(), f.getsampwidth(), f.getframerate()) != (1, 2, RATE):
      raise ValueError("invalid bell source")
    source = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")
  frames, stride = round(duration * RATE), round(step * RATE)
  out = np.zeros(frames + (len(tones) - 1) * stride)
  samples = np.arange(frames)
  envelope = np.clip((frames - 1 - samples) / (.04 * RATE), 0, 1)
  for i, hz in enumerate(tones):
    strike = np.interp(samples * hz / 1047, np.arange(len(source)), source, right=0)
    out[i*stride:i*stride+frames] = strike * envelope
  return np.rint(out * (21900 / np.max(np.abs(out)))).astype("<i2")


def main():
  # Preserve the existing asset paths for installed readers.
  root = Path(__file__).resolve().parent / "voice"
  for key, spec in (PATTERNS | SAMPLED).items():
    build = chime if key in PATTERNS else sampled_chime
    with wave.open(str(root / (key + ".wav")), "wb") as f:
      f.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
      f.writeframes(build(*spec).tobytes())


if __name__ == "__main__":
  main()
