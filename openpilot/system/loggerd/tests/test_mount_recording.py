"""Run the actual launch selection with isolated files and simulated AGNOS commands."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = Path(__file__).resolve().parents[1] / "mount_recording.sh"
UUID = "12345678-1234-4321-9876-123456789abc"

# Moves, probe files and the UUID cache are confined to pytest's temporary directory.
# Never use real sudo, mount, block devices, or the clock for these tests.
MOCKS = r"""
function [ {
  case "$*" in
    "-f /AGNOS ]"|"-b /dev/test1 ]") return 0 ;;
    "! -w $TESTDIR/realdata ]") if [[ $SCENARIO == root_* ]]; then return 0; fi ;;
  esac
  builtin [ "$@"
}
readlink() {
  case "$*" in
    -f*) if [[ $SCENARIO == system_disk ]]; then echo /soc/ufs; else echo /devices/usb4/scsi; fi ;;
    *) echo "$3" ;;
  esac
}
sleep() { echo retry >> "$TESTDIR/events"; }
mountpoint() { [[ -f "$TESTDIR/mounted" ]]; }
findmnt() {
  case "$2" in
    -S) [[ $SCENARIO == busy ]] ;;
    -T) if [[ $3 == "$TESTDIR/realdata" ]] && mountpoint; then echo "$3"; else echo /data; fi ;;
    -M)
      mountpoint || return 1
      case "$5" in
        SOURCE) if [[ $SCENARIO == wrong_source ]]; then echo /dev/other; else echo /dev/test1; fi ;;
        FSTYPE) echo ext4 ;;
        OPTIONS) if [[ $SCENARIO == readonly ]]; then echo ro,nodev; else echo rw,nodev; fi ;;
      esac ;;
  esac
}
findfs() { return 1; }
sudo() {
  echo "$*" >> "$TESTDIR/events"
  [[ $1 == -n ]] || return 1
  case "$2" in
    findfs)
      [[ $SCENARIO != missing && $SCENARIO != root_nocard ]] || return 1
      if [[ $SCENARIO == late && ! -e "$TESTDIR/delay" ]]; then touch "$TESTDIR/delay"; return 1; fi
      if [[ $SCENARIO == label_only && $3 == UUID=* ]]; then return 1; fi
      echo /dev/test1 ;;
    blkid)
      echo "UUID=$UUID"
      if [[ $SCENARIO == wrong_label ]]; then echo LABEL=OTHER; else echo LABEL=OP_RECORD; fi
      if [[ $SCENARIO == wrong_fs ]]; then echo TYPE=vfat; else echo TYPE=ext4; fi ;;
    mkdir) [[ $5 == "$TESTDIR/"* ]] && mkdir -p "$5" ;;
    mount) [[ $SCENARIO != mount_failed ]] && touch "$TESTDIR/mounted" ;;
    chown) [[ $SCENARIO == root_owned || $SCENARIO == root_nocard ]] ;;
    *) return 1 ;;
  esac
}
mv() { command mv -f "$3" "$4"; }
dd() {
  if [[ $SCENARIO == failed_write && $2 != *.internal/* ]] || [[ $SCENARIO == all_writes_fail ]]; then
    return 1
  fi
  [[ $2 == "of=$TESTDIR/"* ]] && printf x > "${2#of=}"
}
"""

def boot(tmp_path, scenario, **settings):
  launch = (ROOT / "launch_chffrplus.sh").read_text()
  start = launch.index('    if [ -z "${LOG_ROOT:-}" ]; then')
  end = launch.index("\n  fi", start)
  command = """
timeout() {
  [[ $SCENARIO != timeout || $3 != 8s ]] || return 124
  shift 5
  bash -c "$PROGRAM" -- "$@"
}
launch_test() {
""" + launch[start:end] + """
}
launch_test
echo "root=$LOG_ROOT"
"""
  (tmp_path / "realdata").mkdir(exist_ok=True)
  events = tmp_path / "events"
  events.write_text("")
  env = dict(PATH=os.defpath, SCENARIO=scenario, TESTDIR=str(tmp_path), UUID=UUID,
             PROGRAM=MOCKS + SCRIPT.read_text().replace("/data/media/0", "$TESTDIR"), **settings)
  result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=True, timeout=5)
  assert not list(tmp_path.rglob(".recording-test.*"))
  return result.stdout + result.stderr, events.read_text()


def test_privileged_discovery_and_cached_uuid(tmp_path):
  out, commands = boot(tmp_path, "normal")
  assert "external ready: /dev/test1" in out
  assert "-n findfs LABEL=OP_RECORD" in commands
  assert "-n mount -t ext4 -o rw,nosuid,nodev" in commands
  assert (tmp_path / ".op-record.uuid").read_text().strip() == UUID
  out, commands = boot(tmp_path, "normal")
  assert f"-n findfs UUID={UUID}" in commands
  assert "external ready" in out and "-n mount" not in commands
  out, commands = boot(tmp_path, "label_only")
  assert "LABEL=OP_RECORD" in commands and "external ready" in out


def test_delayed_card(tmp_path):
  out, commands = boot(tmp_path, "late")
  assert commands.count("retry") == 1 and "external ready" in out


@pytest.mark.parametrize("scenario", ["missing", "busy", "wrong_label", "wrong_fs", "system_disk", "mount_failed"])
def test_keep_internal(tmp_path, scenario):
  out, commands = boot(tmp_path, scenario)
  assert "internal ready" in out and "root=\n" in out
  assert ("-n mount" in commands) == (scenario == "mount_failed")
  assert not (tmp_path / ".op-record.uuid").exists()
  if scenario == "missing":
    assert commands.count("retry") == 2


@pytest.mark.parametrize(("scenario", "message"), [("root_owned", "external ready"), ("root_nocard", "internal ready")])
def test_repair_only_directory_owner(tmp_path, scenario, message):
  old = tmp_path / "realdata" / "00000001--0123456789--0" / "qlog.zst"
  old.parent.mkdir(parents=True)
  old.write_bytes(b"existing recording")
  out, commands = boot(tmp_path, scenario)
  assert message in out
  changes = [s for s in commands.splitlines() if "chown" in s]
  assert changes == [f"-n chown -h --from=0:0 {os.getuid()}:{os.getgid()} -- {tmp_path}/realdata"]
  assert old.read_bytes() == b"existing recording"


def test_refuse_unpaired_replacement(tmp_path):
  (tmp_path / ".op-record.uuid").write_text("f" * 36 + "\n")
  out, commands = boot(tmp_path, "label_only")
  assert "internal ready" in out and "-n mount" not in commands


@pytest.mark.parametrize("scenario", ["wrong_source", "failed_write", "readonly", "timeout", "root_cannot_repair"])
def test_isolate_bad_mount(tmp_path, scenario):
  out, commands = boot(tmp_path, scenario)
  assert "root=/data/media/0/realdata.internal" in out, out
  assert "internal ready" in out
  assert ("chown" in commands) == (scenario == "root_cannot_repair")


def test_no_unverified_path(tmp_path):
  out, _ = boot(tmp_path, "all_writes_fail")
  assert "ERROR:" in out and "root=/dev/null/realdata" in out


def test_respect_explicit_log_root(tmp_path):
  out, commands = boot(tmp_path, "normal", LOG_ROOT="/custom")
  assert "root=/custom" in out and not commands
