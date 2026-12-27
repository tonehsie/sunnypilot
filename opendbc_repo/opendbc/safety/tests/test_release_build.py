#!/usr/bin/env python3
import unittest

from opendbc.safety.tests.libsafety.libsafety_py import _build_libsafety


class TestBuild(unittest.TestCase):
  # Cross-mode TX discovery also visits this build-only suite. It has no CAN messages.
  TX_MSGS = None

  def test_development_build(self):
    _build_libsafety(release=False)

  def test_release_build(self):
    _build_libsafety(release=True)


if __name__ == "__main__":
  unittest.main()
