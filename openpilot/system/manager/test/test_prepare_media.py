"""Run the AGNOS directory setup with real temp paths and no privileged commands."""
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "prepare_media.sh"
MOCKS = r"""
function [ {
  case "$*" in
    "-f /AGNOS ]") return 0 ;;
    "! -w models ]") [[ $SCENARIO == root* && ! -f $BASE/repaired ]] && return 0 ;;
  esac
  builtin [ "$@"
}
id() {
  case "$1" in -un) echo comma ;; *) echo 1000 ;; esac
}
findmnt() {
  [[ $1 == -rn && $2 == -T && $4 == -o && $5 == TARGET,OPTIONS ]] || return 1
  case "$SCENARIO" in
    ro) echo "$BASE ro,nodev" ;;
    mount_*) if [[ $3 == ${SCENARIO#mount_} ]]; then echo "/other rw"; else echo "$BASE rw,nodev"; fi ;;
    unavailable) return 1 ;;
    *) echo "$BASE rw,nodev" ;;
  esac
}
mkdir() {
  [[ $SCENARIO != root_new || $4 != models ]] || return 1
  command mkdir "$@"
}
stat() {
  if [[ $2 == '%a' ]]; then
    if [[ $SCENARIO == cache_mode ]]; then echo 755; else echo 700; fi
  elif [[ $SCENARIO == root* && $4 == models || $SCENARIO == cache_root && $4 == sunnypilot-recording ]]; then
    echo 0:0
  else
    echo 1000:1000
  fi
}
sudo() {
  echo "sudo $*"
  case "$*" in
    "-n mkdir -m 0755 -- models") command mkdir models ;;
    "-n chown -h --from=0:0 1000:1000 -- sunnypilot-recording") [[ $SCENARIO == cache_root ]] ;;
    "-n chown -h --from=0:0 1000:1000 -- models") [[ $SCENARIO != root_denied ]] && touch "$BASE/repaired" ;;
    *) return 1 ;;
  esac
}
"""


def run_setup(tmp_path, scenario="normal", *, success=True):
  base = tmp_path.resolve()
  script = SCRIPT.read_text().replace("/data", "$BASE")
  proc = subprocess.run(["bash", "-c", MOCKS + script], env=dict(PATH=os.defpath, BASE=str(base), SCENARIO=scenario),
                        cwd=base, capture_output=True, text=True, timeout=5)
  assert (proc.returncode == 0) == success, proc.stdout + proc.stderr
  return proc.stdout + proc.stderr


def test_clean_install_and_repeated_boot(tmp_path):
  media = tmp_path / "media/0"
  assert "sudo" not in run_setup(tmp_path)
  assert (tmp_path / "sunnypilot-recording").stat().st_mode & 0o777 == 0o700
  files = (media / "models/test.download", media / "osm/offline/tile", media / "realdata/clip")
  for file in files:
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(b"keep")
    file.chmod(0o600)
  (media / "osm").chmod(0o500)
  assert "sudo" not in run_setup(tmp_path)
  assert (media / "osm").stat().st_mode & 0o700 == 0o700
  assert all(file.read_bytes() == b"keep" and file.stat().st_mode & 0o777 == 0o600 for file in files)


@pytest.mark.parametrize("scenario", ["cache_mode", "cache_root", "mount_sunnypilot-recording", "link"])
def test_recording_cache_is_independent_of_shared_media(tmp_path, scenario):
  media = tmp_path / "media/0"
  media.mkdir(parents=True)
  media.chmod(0o755)
  before = media.stat()
  cache = tmp_path / "sunnypilot-recording"
  if scenario == "link":
    cache.symlink_to(media)
  else:
    cache.mkdir(mode=0o755)
  ok = scenario in ("cache_mode", "cache_root")
  out = run_setup(tmp_path, scenario, success=ok)
  assert ("cache directory ready" in out) == ok
  assert "models ready" in out and "osm ready" in out
  if scenario == "cache_root":
    assert "sudo -n chown -h --from=0:0 1000:1000 -- sunnypilot-recording" in out
  else:
    assert "sudo" not in out
  if scenario == "cache_mode":
    assert cache.stat().st_mode & 0o777 == 0o700
  after = media.stat()
  assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)


@pytest.mark.parametrize("scenario", ["root_new", "root_old", "root_denied"])
def test_privileged_action_is_limited_to_leaf(tmp_path, scenario):
  media = tmp_path / "media/0"
  media.mkdir(parents=True)
  if scenario != "root_new":
    (media / "models").mkdir()
  out = run_setup(tmp_path, scenario, success=scenario != "root_denied")
  assert "sudo -n chown -h --from=0:0 1000:1000 -- models" in out
  assert out.count("sudo") == (2 if scenario == "root_new" else 1)
  assert "osm ready" in out and (media / "osm").is_dir()


@pytest.mark.parametrize("scenario", ["ro", "unavailable", "mount_media", "mount_0", "mount_models"])
def test_unsafe_mount(tmp_path, scenario):
  media = tmp_path / "media/0"
  (media / "models").mkdir(parents=True)
  assert "sudo" not in run_setup(tmp_path, scenario, success=False)
  assert (media / "osm").exists() == (scenario == "mount_models")


@pytest.mark.parametrize("relative", ["media", "media/0", "media/0/models", "media/0/osm"])
def test_no_symlink_traversal(tmp_path, relative):
  link = tmp_path / relative
  link.parent.mkdir(parents=True, exist_ok=True)
  external = tmp_path / "elsewhere"
  external.mkdir()
  link.symlink_to(external)
  assert "sudo" not in run_setup(tmp_path, success=False)
  assert not list(external.iterdir())


def test_regular_file_never_replaced(tmp_path):
  media = tmp_path / "media/0"
  media.mkdir(parents=True)
  (media / "models").write_text("original")
  out = run_setup(tmp_path, success=False)
  assert "models unavailable" in out and "osm ready" in out
  assert (media / "models").read_text() == "original"


@pytest.mark.parametrize("log_root", ["", "/custom"])
def test_media_timeout_does_not_replace_recording_selection(log_root):
  launch = (SCRIPT.parents[3] / "launch_chffrplus.sh").read_text()
  start = launch.index("    agnos_init\n")
  end = launch.index("\n  fi", start)
  script = """
agnos_init() { :; }
timeout() {
  echo "$5"
  [[ $5 != */prepare_media.sh ]] || return 124
}
launch_test() {
""" + launch[start:end] + """
}
launch_test
echo "root=$LOG_ROOT"
"""
  proc = subprocess.run(["bash", "-ec", script], env=dict(PATH=os.defpath, LOG_ROOT=log_root),
                        capture_output=True, text=True, check=True, timeout=5)
  assert "prepare_media.sh" in proc.stdout and "continuing startup" in proc.stderr
  assert ("mount_recording.sh" in proc.stdout) == (not log_root)
  assert f"root={log_root}\n" in proc.stdout
