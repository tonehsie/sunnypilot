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
    "! -r $MEDIA/realdata ]") if [[ $SCENARIO == unreadable ]]; then return 0; fi ;;
    "-r $MEDIA/realdata ]") if [[ $SCENARIO == unreadable ]]; then return 1; fi ;;
    "! -w $TESTDIR/realdata ]") if [[ $SCENARIO == root_* ]]; then return 0; fi ;;
  esac
  builtin [ "$@"
}
readlink() {
  case "$*" in
    -f*) if [[ $SCENARIO == system_disk ]]; then echo /soc/ufs; else echo /devices/usb4/scsi; fi ;;
    "-e -- $MEDIA") echo "$MEDIA_RESOLVED" ;;
    *" -- $MEDIA/"*) if [[ -L $3 ]]; then command readlink "$3"; else echo "$3"; fi ;;
    *) echo "$3" ;;
  esac
}
sleep() { echo retry >> "$TESTDIR/events"; }
stat() { [[ $2 == '%a' && $4 == "$CACHE_DIR" ]] && echo 700; }
mountpoint() { [[ -f "$TESTDIR/mounted" ]]; }
findmnt() {
  case "$2" in
    -S) [[ $SCENARIO == busy ]] ;;
    -T)
      if [[ $3 == "$CACHE_DIR" && $SCENARIO == cache_mount ]]; then echo "$CACHE_DIR"
      elif [[ $3 == "$MEDIA" && $SCENARIO == parent_mount ]]; then echo "$MEDIA"
      elif [[ $3 == "$MEDIA/realdata" ]] && mountpoint; then echo "$3"
      else echo /data; fi ;;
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
mkdir() {
  echo "user mkdir $*" >> "$TESTDIR/events"
  [[ $1 == -- && ( $2 == "$MEDIA/realdata" || $2 == "$MEDIA/realdata.internal" ) ]] || return 1
  [[ $SCENARIO != sudo_* ]] && command mkdir "$2"
}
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
    mkdir)
      [[ $# == 4 && $3 == -- && ( $4 == "$MEDIA/realdata" || $4 == "$MEDIA/realdata.internal" ) ]] || return 1
      command mkdir "$4" ;;
    mount) [[ $SCENARIO != mount_failed ]] && touch "$TESTDIR/mounted" ;;
    chown) [[ $SCENARIO == root_owned || $SCENARIO == root_nocard || $SCENARIO == unreadable ]] ;;
    *) return 1 ;;
  esac
}
mv() { [[ $SCENARIO != cache_full ]] && command mv -f "$3" "$4"; }
dd() {
  if [[ $SCENARIO == failed_write && $2 != *.internal/* ]] || [[ $SCENARIO == all_writes_fail ]]; then
    return 1
  fi
  [[ $2 == "of=$MEDIA/"* ]] && printf x > "${2#of=}"
}
"""

def boot(tmp_path, scenario, *, media=None, **settings):
  launch = (ROOT / "launch_chffrplus.sh").read_text()
  start = launch.index('    if [ -z "${LOG_ROOT:-}" ]; then')
  end = launch.index("\n  fi", start)
  command = """
timeout() {
  [[ ( $SCENARIO != timeout && $SCENARIO != sudo_internal ) || $3 != 8s ]] || return 124
  shift 5
  bash -c "$PROGRAM" -- "$@"
}
launch_test() {
""" + launch[start:end] + """
}
launch_test
echo "root=$LOG_ROOT"
"""
  if media is None:
    media = tmp_path
    (media / "realdata").mkdir(exist_ok=True)
  events = tmp_path / "events"
  events.write_text("")
  cache_dir = tmp_path / "sunnypilot-recording"
  if not cache_dir.exists() and scenario != "cache_missing":
    cache_dir.mkdir(mode=0o700)
  program = SCRIPT.read_text().replace("/data/media/0", "$MEDIA").replace("/data/sunnypilot-recording", "$CACHE_DIR")
  env = dict(PATH=os.defpath, SCENARIO=scenario, TESTDIR=str(tmp_path), UUID=UUID, MEDIA=str(media),
             MEDIA_RESOLVED=str(media.resolve()), CACHE_DIR=str(cache_dir), PROGRAM=MOCKS + program, **settings)
  result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=True, timeout=5)
  assert not list(tmp_path.rglob(".recording-test.*"))
  return result.stdout + result.stderr, events.read_text()


def test_privileged_discovery_and_cached_uuid(tmp_path):
  out, commands = boot(tmp_path, "normal")
  assert "external ready: /dev/test1" in out
  assert "-n findfs LABEL=OP_RECORD" in commands
  assert "-n mount -t ext4 -o rw,nosuid,nodev" in commands
  assert (tmp_path / "sunnypilot-recording/.op-record.uuid").read_text().strip() == UUID
  assert not (tmp_path / ".op-record.uuid").exists()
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
  assert not (tmp_path / "sunnypilot-recording/.op-record.uuid").exists()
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
  assert not (tmp_path / "sunnypilot-recording/.op-record.uuid").exists()


def test_migrate_verified_pairing_and_prefer_private_copy(tmp_path):
  legacy = tmp_path / ".op-record.uuid"
  current = tmp_path / "sunnypilot-recording/.op-record.uuid"
  legacy.write_text(UUID + "\n")
  out, commands = boot(tmp_path, "normal")
  assert f"findfs UUID={UUID}" in commands and "card UUID saved" in out
  assert current.read_bytes() == legacy.read_bytes()
  assert current.stat().st_mode & 0o777 == 0o600
  legacy.write_text("a" * 36 + "\n")
  out, commands = boot(tmp_path, "normal")
  assert f"findfs UUID={UUID}" in commands and "external ready" in out
  assert legacy.read_text() == "a" * 36 + "\n"


@pytest.mark.parametrize("scenario", ["cache_mount", "cache_full", "cache_missing", "cache_link"])
def test_cache_failure_never_redirects_recording_or_writes_to_media(tmp_path, scenario):
  folder = tmp_path / "sunnypilot-recording"
  if scenario == "cache_link":
    folder.symlink_to(tmp_path)
  out, _ = boot(tmp_path, scenario)
  assert "external ready" in out and "card UUID saved" not in out
  assert not list(folder.glob(".op-record.uuid*"))
  assert not list(tmp_path.glob(".op-record.uuid*"))


@pytest.mark.parametrize("scenario", ["wrong_source", "failed_write", "readonly", "timeout", "root_cannot_repair", "unreadable"])
def test_isolate_bad_mount(tmp_path, scenario):
  out, commands = boot(tmp_path, scenario)
  assert "root=/data/media/0/realdata.internal" in out, out
  assert "internal ready" in out
  assert ("chown" in commands) == (scenario in ("root_cannot_repair", "unreadable"))


def test_no_unverified_path(tmp_path):
  out, _ = boot(tmp_path, "all_writes_fail")
  assert "ERROR:" in out and "root=/dev/null/realdata" in out


def test_respect_explicit_log_root(tmp_path):
  out, commands = boot(tmp_path, "normal", LOG_ROOT="/custom")
  assert "root=/custom" in out and not commands


@pytest.mark.parametrize("case", ["missing_parent", "parent_mount", "parent_link", "ancestor_link"])
def test_reject_unsafe_or_missing_parent_before_discovery(tmp_path, case):
  base = tmp_path / "media"
  media = base / "0"
  if case == "parent_mount":
    media.mkdir(parents=True)
  elif case in ("parent_link", "ancestor_link"):
    other = tmp_path / "other"
    other.mkdir()
    if case == "parent_link":
      base.mkdir()
      media.symlink_to(other, target_is_directory=True)
    else:
      (other / "0").mkdir()
      base.symlink_to(other, target_is_directory=True)
  out, commands = boot(tmp_path, case, media=media)
  assert "unsafe or missing internal media directory" in out
  assert "root=/dev/null/realdata" in out
  assert not commands
  if case == "missing_parent":
    assert not base.exists()
  else:
    assert not list(media.iterdir())


@pytest.mark.parametrize(("scenario", "leaf"), [
  ("normal", "realdata"), ("missing", "realdata"), ("timeout", "realdata.internal"),
  ("sudo_external", "realdata"), ("sudo_internal", "realdata.internal"),
])
def test_create_only_leaf_as_user_first(tmp_path, scenario, leaf):
  media = tmp_path / "media" / "0"
  media.mkdir(parents=True)
  out, commands = boot(tmp_path, scenario, media=media)
  assert "ready:" in out and (media / leaf).is_dir()
  attempts = [s for s in commands.splitlines() if "mkdir" in s]
  assert attempts == [f"user mkdir -- {media / leaf}"] + ([f"-n mkdir -- {media / leaf}"] if scenario.startswith("sudo_") else [])
  assert "chown" not in commands


def test_reject_linked_recording_directories(tmp_path):
  other = tmp_path / "other"
  other.mkdir()
  for leaf in ("realdata", "realdata.internal"):
    (tmp_path / leaf).symlink_to(other, target_is_directory=True)
  out, commands = boot(tmp_path, "normal", media=tmp_path)
  assert "root=/dev/null/realdata" in out and not commands
  assert not list(other.iterdir())
